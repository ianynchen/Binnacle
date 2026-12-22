"""Integration tests for LifecycleEngine (needs a live Postgres; see
conftest.pg_dsn). docs/binnacle-core/components/03-lifecycle-engine.md's exit-matrix and acts
tables ARE the spec these tests mirror; REQUIREMENTS FR-3/4/5 resolve any cell
03 leaves ambiguous.

Layout:
- TestRecordAndRecordLongTerm: authority, UnknownDomain, idempotency for the two
  recording acts (no "from status" — they create rows, not transition them).
- TestMatrix*: the exhaustive (act x actor-kind x from-status) tables, one class
  per act, each parametrize table mirroring 03's rows.
- test_property_random_walk: a random legal walk over >=30 decisions, >=200
  acts, asserting the I-1 fold invariant and content immutability hold for
  every decision afterward. Status-neutral acts (`supplement`,
  `partially_supersede`) are in the walk precisely because they must NOT move
  a status: the driver never updates its tracked status for them, so the final
  I-1 check fails if either ever starts contributing to the fold.
- TestTargeted: refined multi-source consolidation, pending-LT-claim execution,
  cross-tier supersede refusal, cycle refusal, the promote-vs-supersede race,
  and recommend-on-archived's implicit reactivation.

A note on why some item-driven acts' "terminal status" matrix cells are absent:
every act that moves a decision OUT of current/not_promoted (discard, supersede,
archive-refusal aside) also auto-voids that decision's open queue items in the
same transaction (FR-4.3). So a `promote`/`decline` queue item can never remain
open while its decision has already drifted to a terminal status via normal,
sequential use — that specific cell is only reachable through a genuine
concurrent race, which `TestTargeted::test_promote_vs_supersede_race` exercises
directly instead of being faked here.
"""

import asyncio
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest

from binnacle_core.adapters.postgres_store import PostgresStore
from binnacle_core.application.lifecycle import LifecycleEngine
from binnacle_core.application.ports import Tx
from binnacle_core.domain.errors import (
    AuthorityViolation,
    DecisionNotFound,
    IdempotencyConflict,
    InvalidResolution,
    InvalidTransition,
    ItemAlreadyResolved,
    ItemNotFound,
    UnknownDomain,
)
from binnacle_core.domain.models import (
    Actor,
    Decision,
    DeclaredPartialReplacement,
    NewDecision,
    Transition,
)

HUMAN = Actor("human", "alice")
RECORDER = Actor("agent", "meridian/recorder")
OTHER_AGENT = Actor("agent", "meridian/other")
ENGINE_ACTOR = Actor("engine", "binnacle")


@pytest.fixture()
async def store(pg_dsn: str, scratch_schema: str) -> AsyncIterator[PostgresStore]:
    s = PostgresStore(dsn=pg_dsn, schema_name=scratch_schema, embedding_dim=768)
    await s.migrate()
    async with s.transaction() as tx:
        await s.upsert_domain(
            tx, "eng", "engineering", True, HUMAN.as_str(), "domain_created", None
        )
    yield s
    await s.aclose()


@pytest.fixture()
def engine(store: PostgresStore) -> LifecycleEngine:
    return LifecycleEngine(store)


def _nd(**overrides: Any) -> NewDecision:
    base: dict[str, Any] = {
        "domain": "eng",
        "scenario": "adopt exponential backoff",
        "outcome": "retries use exponential backoff",
        "reasoning": "reduces thundering herd",
        "source": "test-suite",
    }
    base.update(overrides)
    return NewDecision(**base)


def _fold(transitions: list[Transition]) -> str | None:
    """I-1: a decision's status is the last non-null `new_status` in its
    transitions, in (at, transition_id) order — the same order `history()`
    already returns them in."""
    non_null = [t.new_status for t in transitions if t.new_status is not None]
    return non_null[-1] if non_null else None


# All content columns (I-3) except `status` (the whole point of the walk) and
# the relational `supersedes`/`supplements` projections, which legitimately
# grow over a decision's life as later acts add NEW links referencing it
# (append-only — not a content mutation).
_CONTENT_FIELDS = (
    "domain",
    "scenario",
    "outcome",
    "reasoning",
    "source",
    "recorded_by",
    "recorded_at",
    "decided_at",
    "options_considered",
    "consequences",
    "confidence",
    "valid_from",
    "valid_until",
    "refs",
    "metadata",
)


def _content_snapshot(d: Decision) -> dict[str, Any]:
    return {field: getattr(d, field) for field in _CONTENT_FIELDS}


async def _snapshot(store: PostgresStore, decision_id: UUID) -> dict[str, Any]:
    """The ground-truth persisted content, fetched fresh rather than trusted
    from an insert-time call's return value — `decided_at` in particular can
    differ: the schema column is NOT NULL and defaults to `recorded_at` at
    insert time even when the caller passed `decided_at=None`."""
    d = await store.get_decision(decision_id)
    assert d is not None
    return _content_snapshot(d)


async def _status(store: PostgresStore, decision_id: UUID) -> str:
    d = await store.get_decision(decision_id)
    assert d is not None
    return d.status


async def reach(
    engine: LifecycleEngine,
    store: PostgresStore,
    tier: str,
    status: str,
    *,
    recorded_by: Actor = RECORDER,
) -> Decision:
    """Build a decision in EXACTLY `(tier, status)`, using only legal engine acts
    (never raw store writes) — so every matrix test's setup is itself proof the
    state is reachable through the public API."""
    if tier == "short_term":
        d = await engine.record(_nd(), recorded_by)
        if status == "current":
            return d
        if status == "not_promoted":
            item_id = await engine.recommend(d.decision_id, recorded_by, "consider")
            assert item_id is not None
            await engine.decline(item_id, HUMAN, "not yet")
        elif status == "promoted":
            item_id = await engine.recommend(d.decision_id, recorded_by, "consider")
            assert item_id is not None
            await engine.promote(item_id, HUMAN)
        elif status == "superseded":
            successor = await engine.record(_nd(scenario="successor"), recorded_by)
            await engine.supersede(successor.decision_id, d.decision_id, recorded_by)
        elif status == "discarded":
            await engine.discard(d.decision_id, recorded_by, "junk")
        elif status == "archived":
            await engine.archive([d.decision_id], ENGINE_ACTOR)
        else:
            raise ValueError(f"unreachable short_term status: {status}")
    else:
        d = await engine.record_long_term(_nd(), HUMAN)
        if status == "current":
            return d
        if status == "superseded":
            successor = await engine.record_long_term(_nd(scenario="successor"), HUMAN)
            await engine.supersede(successor.decision_id, d.decision_id, HUMAN)
        elif status == "retired":
            await engine.retire(d.decision_id, HUMAN, "no longer applies")
        else:
            raise ValueError(f"unreachable long_term status: {status}")
    refetched = await store.get_decision(d.decision_id)
    assert refetched is not None
    return refetched


async def expect(call: Callable[[], Awaitable[Any]], expected: type[BaseException] | None) -> Any:
    """Run `call()`; assert it either succeeds (expected=None) or raises exactly
    `expected`."""
    if expected is None:
        return await call()
    with pytest.raises(expected):
        await call()
    return None


# ===========================================================================
# record / record_long_term — no "from status" (they create rows)
# ===========================================================================


class TestRecordAndRecordLongTerm:
    async def test_record_allows_any_actor(self, engine: LifecycleEngine) -> None:
        for actor in (HUMAN, RECORDER, ENGINE_ACTOR):
            d = await engine.record(_nd(), actor)
            assert d.status == "current"
            assert d.tier == "short_term"

    async def test_record_unknown_domain_raises(self, engine: LifecycleEngine) -> None:
        with pytest.raises(UnknownDomain):
            await engine.record(_nd(domain="nonexistent"), RECORDER)

    async def test_record_identical_retry_is_a_noop(self, engine: LifecycleEngine) -> None:
        from uuid import uuid4

        fixed_id = uuid4()
        first = await engine.record(_nd(decision_id=fixed_id), RECORDER)
        second = await engine.record(_nd(decision_id=fixed_id), RECORDER)
        assert first.decision_id == second.decision_id == fixed_id
        assert first.recorded_at == second.recorded_at

    async def test_record_long_term_requires_human(self, engine: LifecycleEngine) -> None:
        d = await engine.record_long_term(_nd(), HUMAN)
        assert d.tier == "long_term"
        assert d.status == "current"
        for actor in (RECORDER, ENGINE_ACTOR):
            with pytest.raises(AuthorityViolation):
                await engine.record_long_term(_nd(), actor)

    async def test_record_long_term_writes_recorded_and_promoted_transitions(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await engine.record_long_term(_nd(), HUMAN)
        hist = await store.history(d.decision_id)
        actions = [t.action for t in hist.transitions]
        assert actions == ["recorded", "promoted"]
        assert _fold(hist.transitions) == "current"

    async def test_record_long_term_unknown_domain_raises(self, engine: LifecycleEngine) -> None:
        with pytest.raises(UnknownDomain):
            await engine.record_long_term(_nd(domain="nonexistent"), HUMAN)

    async def test_cross_tier_id_reuse_is_not_idempotent(self, engine: LifecycleEngine) -> None:
        """`content_hash` never covers `tier` — reusing an id across `record`
        (short-term) and `record_long_term` with otherwise-identical content
        must not silently return the wrong-tier row as if it were the same
        idempotent request."""
        from uuid import uuid4

        fixed_id = uuid4()
        await engine.record(_nd(decision_id=fixed_id), RECORDER)
        with pytest.raises(IdempotencyConflict):
            await engine.record_long_term(_nd(decision_id=fixed_id), HUMAN)


class TestRecordDeclaredSupplements:
    """FR-1.4: `supplements=` declared at record time — symmetric to
    `supersedes` handling above (FR-5's authority rule): short-term targets
    link inline with NO status change (FR-5.3); long-term targets file a
    pending `queue(kind='link')` item for a human to execute later via
    `apply_item` (I-2)."""

    async def test_short_term_target_links_inline(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        target = await engine.record(_nd(scenario="base decision"), RECORDER)
        new = await engine.record(
            _nd(scenario="supplementary detail", supplements=[target.decision_id]), RECORDER
        )
        assert await _status(store, target.decision_id) == "current"
        target_hist = await store.history(target.decision_id)
        new_hist = await store.history(new.decision_id)
        assert "supplement_linked" in [t.action for t in target_hist.transitions]
        assert "supplement_linked" in [t.action for t in new_hist.transitions]
        assert any(
            link.kind == "SUPPLEMENTS"
            and link.from_id == new.decision_id
            and link.to_id == target.decision_id
            for link in target_hist.links
        )

    async def test_long_term_target_files_pending_link_item(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        target = await engine.record_long_term(_nd(scenario="durable policy"), HUMAN)
        new = await engine.record(
            _nd(scenario="agent notes a supplement", supplements=[target.decision_id]), RECORDER
        )
        # A long-term target only gets a pending claim (I-2) — no link yet.
        target_hist = await store.history(target.decision_id)
        assert target_hist.links == []
        assert await _status(store, target.decision_id) == "current"

        open_items = await store.open_queue(kinds=["link"])
        matching = [
            v
            for v in open_items.items
            if v.item.decision_id == new.decision_id and v.item.target_id == target.decision_id
        ]
        assert len(matching) == 1
        item_id = matching[0].item.item_id

        await engine.apply_item(item_id, HUMAN)
        target_hist = await store.history(target.decision_id)
        assert any(
            link.kind == "SUPPLEMENTS" and link.from_id == new.decision_id
            for link in target_hist.links
        )

    async def test_mixed_supersedes_and_supplements_in_one_record(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        supersede_target = await engine.record(_nd(scenario="stale decision"), RECORDER)
        supplement_target = await engine.record(_nd(scenario="related decision"), RECORDER)
        new = await engine.record(
            _nd(
                scenario="consolidated decision",
                supersedes=[supersede_target.decision_id],
                supplements=[supplement_target.decision_id],
            ),
            RECORDER,
        )
        assert await _status(store, supersede_target.decision_id) == "superseded"
        assert await _status(store, supplement_target.decision_id) == "current"
        new_hist = await store.history(new.decision_id)
        actions = [t.action for t in new_hist.transitions]
        assert "superseded" in actions
        assert "supplement_linked" in actions


# ===========================================================================
# recommend — any actor; archived implicitly reactivates
# ===========================================================================


class TestMatrixRecommend:
    @pytest.mark.parametrize(
        ("tier", "status", "expected"),
        [
            ("short_term", "current", None),
            ("short_term", "not_promoted", None),
            ("short_term", "archived", None),
            ("short_term", "promoted", InvalidTransition),
            ("short_term", "superseded", InvalidTransition),
            ("short_term", "discarded", InvalidTransition),
            ("long_term", "current", InvalidTransition),
            ("long_term", "superseded", InvalidTransition),
        ],
    )
    @pytest.mark.parametrize("actor", [HUMAN, RECORDER, ENGINE_ACTOR])
    async def test_recommend_matrix(
        self,
        engine: LifecycleEngine,
        store: PostgresStore,
        tier: str,
        status: str,
        actor: Actor,
        expected: type[BaseException] | None,
    ) -> None:
        d = await reach(engine, store, tier, status)
        result = await expect(lambda: engine.recommend(d.decision_id, actor, "why"), expected)
        if expected is None:
            assert isinstance(result, int)

    async def test_recommend_unknown_decision_raises(self, engine: LifecycleEngine) -> None:
        from uuid import uuid4

        with pytest.raises(DecisionNotFound):
            await engine.recommend(uuid4(), RECORDER, "why")

    async def test_second_recommend_dedups_the_item_but_still_logs_the_transition(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Structural dedup (`idx_queue_dedup`) means a second open `promote`
        item is never created, but FR-3.1's transition log is an audit trail of
        every act attempted — the second `recommended` transition still lands."""
        d = await engine.record(_nd(), RECORDER)
        first = await engine.recommend(d.decision_id, RECORDER, "first look")
        assert first is not None

        second = await engine.recommend(d.decision_id, HUMAN, "second look")
        assert second is None

        hist = await store.history(d.decision_id)
        recommended = [t for t in hist.transitions if t.action == "recommended"]
        assert len(recommended) == 2
        assert [t.reason for t in recommended] == ["first look", "second look"]

        open_items = await store.open_queue(kinds=["promote"])
        matching = [v for v in open_items.items if v.item.decision_id == d.decision_id]
        assert len(matching) == 1
        assert matching[0].item.item_id == first


# ===========================================================================
# promote / decline — human only; item-driven
# ===========================================================================


class TestMatrixPromote:
    @pytest.mark.parametrize("status", ["current", "not_promoted"])
    async def test_human_succeeds(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        copy = await engine.promote(item_id, HUMAN)
        assert copy.tier == "long_term"
        assert copy.status == "current"
        assert await _status(store, d.decision_id) == "promoted"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(AuthorityViolation):
            await engine.promote(item_id, actor)

    async def test_wrong_item_kind_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt = await reach(engine, store, "long_term", "current")
        d = await reach(engine, store, "short_term", "current")
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "supersede", d.decision_id, lt.decision_id, RECORDER, None, None
            )
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.promote(item_id, HUMAN)

    async def test_unknown_item_raises_item_not_found(self, engine: LifecycleEngine) -> None:
        with pytest.raises(ItemNotFound):
            await engine.promote(999_999_999, HUMAN)

    async def test_promote_voids_stray_open_items_on_source(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """`promoted` is terminal — a second, unrelated open item left on the
        source must be voided too (I-4), not just the triggering promote item."""
        d = await reach(engine, store, "short_term", "current")
        promote_item_id = await engine.recommend(d.decision_id, RECORDER, "promote me")
        assert promote_item_id is not None
        other = await engine.record(_nd(scenario="unrelated candidate"), RECORDER)
        async with store.transaction() as tx:
            stray_item_id = await store.enqueue(
                tx, "link", d.decision_id, other.decision_id, RECORDER, "maybe related", 0.5
            )
        assert stray_item_id is not None

        await engine.promote(promote_item_id, HUMAN)

        with pytest.raises(ItemAlreadyResolved):
            await engine.apply_item(stray_item_id, HUMAN)
        hist = await store.history(d.decision_id)
        voided_item_ids = {
            t.payload["item_id"]
            for t in hist.transitions
            if t.action == "voided" and t.payload is not None
        }
        assert stray_item_id in voided_item_ids


class TestMatrixDecline:
    @pytest.mark.parametrize("status", ["current", "not_promoted"])
    async def test_human_succeeds(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        await engine.decline(item_id, HUMAN, "not ready")
        assert await _status(store, d.decision_id) == "not_promoted"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(AuthorityViolation):
            await engine.decline(item_id, actor, "no")


# ===========================================================================
# promote_refined — human only; sources checked directly (reachable matrix)
# ===========================================================================


class TestMatrixPromoteRefined:
    @pytest.mark.parametrize(
        ("tier", "status", "expected"),
        [
            ("short_term", "current", None),
            ("short_term", "not_promoted", None),
            ("short_term", "promoted", InvalidTransition),
            ("short_term", "superseded", InvalidTransition),
            ("short_term", "discarded", InvalidTransition),
            ("short_term", "archived", InvalidTransition),
            ("long_term", "current", InvalidTransition),
        ],
    )
    async def test_source_status_matrix(
        self,
        engine: LifecycleEngine,
        store: PostgresStore,
        tier: str,
        status: str,
        expected: type[BaseException] | None,
    ) -> None:
        source = await reach(engine, store, tier, status)
        result = await expect(
            lambda: engine.promote_refined([source.decision_id], _nd(scenario="refined"), HUMAN),
            expected,
        )
        if expected is None:
            assert result.tier == "long_term"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        source = await reach(engine, store, "short_term", "current")
        with pytest.raises(AuthorityViolation):
            await engine.promote_refined([source.decision_id], _nd(), actor)

    async def test_empty_sources_raises_value_error(self, engine: LifecycleEngine) -> None:
        with pytest.raises(ValueError, match="at least one source"):
            await engine.promote_refined([], _nd(), HUMAN)


# ===========================================================================
# discard — FR-3.3 recorder-of-own-current or human
# ===========================================================================


class TestMatrixDiscard:
    async def test_recorder_may_discard_own_current(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        await engine.discard(d.decision_id, RECORDER, "junk")
        assert await _status(store, d.decision_id) == "discarded"

    async def test_human_may_discard_any_current(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        await engine.discard(d.decision_id, HUMAN, "junk")
        assert await _status(store, d.decision_id) == "discarded"

    async def test_non_recorder_agent_refused_on_current(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        with pytest.raises(AuthorityViolation):
            await engine.discard(d.decision_id, OTHER_AGENT, "junk")

    @pytest.mark.parametrize("status", ["not_promoted", "archived"])
    async def test_recorder_refused_off_current(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        with pytest.raises(AuthorityViolation):
            await engine.discard(d.decision_id, RECORDER, "junk")

    @pytest.mark.parametrize("status", ["not_promoted", "archived"])
    async def test_human_may_discard_off_current(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        await engine.discard(d.decision_id, HUMAN, "junk")
        assert await _status(store, d.decision_id) == "discarded"

    @pytest.mark.parametrize("status", ["promoted", "superseded", "discarded"])
    async def test_terminal_statuses_refused(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        with pytest.raises(InvalidTransition):
            await engine.discard(d.decision_id, HUMAN, "junk")

    async def test_long_term_never_discardable(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "long_term", "current")
        with pytest.raises(InvalidTransition):
            await engine.discard(d.decision_id, HUMAN, "junk")

    async def test_discard_voids_open_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        await engine.discard(d.decision_id, HUMAN, "actually junk")
        with pytest.raises(ItemAlreadyResolved):
            await engine.decline(item_id, HUMAN, "too late")


# ===========================================================================
# supersede — FR-5.2a tier symmetry
# ===========================================================================


class TestMatrixSupersede:
    @pytest.mark.parametrize("status", ["current", "not_promoted"])
    @pytest.mark.parametrize("actor", [HUMAN, RECORDER, ENGINE_ACTOR])
    async def test_short_term_ungated(
        self, engine: LifecycleEngine, store: PostgresStore, status: str, actor: Actor
    ) -> None:
        old = await reach(engine, store, "short_term", status)
        new = await engine.record(_nd(scenario="successor"), RECORDER)
        await engine.supersede(new.decision_id, old.decision_id, actor)
        assert await _status(store, old.decision_id) == "superseded"

    @pytest.mark.parametrize("status", ["promoted", "superseded", "discarded", "archived"])
    async def test_short_term_terminal_refused(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        old = await reach(engine, store, "short_term", status)
        new = await engine.record(_nd(scenario="successor"), RECORDER)
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, RECORDER)

    async def test_long_term_requires_human_and_long_term_successor(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="successor"), HUMAN)
        await engine.supersede(new.decision_id, old.decision_id, HUMAN)
        assert await _status(store, old.decision_id) == "superseded"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_long_term_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="successor"), HUMAN)
        with pytest.raises(AuthorityViolation):
            await engine.supersede(new.decision_id, old.decision_id, actor)

    async def test_long_term_terminal_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "long_term", "superseded")
        new = await engine.record_long_term(_nd(scenario="another"), HUMAN)
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, HUMAN)

    async def test_unknown_old_raises_decision_not_found(self, engine: LifecycleEngine) -> None:
        from uuid import uuid4

        new = await engine.record(_nd(), RECORDER)
        with pytest.raises(DecisionNotFound):
            await engine.supersede(new.decision_id, uuid4(), RECORDER)

    async def test_supersede_voids_target_open_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(old.decision_id, RECORDER, "why")
        assert item_id is not None
        new = await engine.record(_nd(scenario="successor"), RECORDER)
        await engine.supersede(new.decision_id, old.decision_id, RECORDER)
        with pytest.raises(ItemAlreadyResolved):
            await engine.decline(item_id, HUMAN, "too late")


# ===========================================================================
# partially_supersede — no status change; three refusals (FR-3.1a/3.1b)
# ===========================================================================


class TestMatrixPartiallySupersede:
    """FR-3.1a/ADR 0002: `PARTIALLY_SUPERSEDES` records that a later decision
    replaced SOME of a decision's rulings and left the rest in force. Shaped on
    `supplement` (a link that changes no status), not on `supersede`: authority
    is the human gate only when the target is long-term, and no tier symmetry is
    required, because FR-5.2a governs whole replacement only — only whole
    replacement ends a decision's force.
    """

    @pytest.mark.parametrize("actor", [HUMAN, RECORDER, ENGINE_ACTOR])
    @pytest.mark.parametrize("from_status", ["current", "not_promoted", "superseded", "archived"])
    async def test_target_keeps_exactly_the_status_it_had(
        self,
        engine: LifecycleEngine,
        store: PostgresStore,
        actor: Actor,
        from_status: str,
    ) -> None:
        """The whole point of the relation (FR-3.1a): the target remains the
        authority for every ruling the replacer did not touch, so its status
        must not move — from ANY status it was already in, including
        `superseded` (FR-3.1b permits partially replacing a dead decision; FR-5.3
        says whether that is worth recording is not Binnacle's judgment)."""
        old = await reach(engine, store, "short_term", from_status)
        new = await engine.record(_nd(scenario="replaces one ruling"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "the retry-count ruling", actor
        )
        assert await _status(store, old.decision_id) == from_status
        assert await _status(store, new.decision_id) == "current"

    async def test_status_fold_ignores_partial_replacement_linked(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """I-1 + FR-3.1a: `status` is the fold of the transition log — the last
        non-null `new_status`. `partial_replacement_linked` must therefore write
        `new_status=None` on BOTH sides; the moment it carries one, it starts
        contributing to the fold and a partially-replaced decision silently
        changes status. Asserted at the transition level (not just by comparing
        statuses) so the test fails on the cause, not only on one visible
        symptom of it."""
        old = await reach(engine, store, "short_term", "not_promoted")
        new = await engine.record(_nd(scenario="replaces one ruling"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "the backoff ruling", RECORDER
        )

        for decision_id, expected in (
            (old.decision_id, "not_promoted"),
            (new.decision_id, "current"),
        ):
            hist = await store.history(decision_id)
            linked = [t for t in hist.transitions if t.action == "partial_replacement_linked"]
            assert len(linked) == 1
            assert linked[0].new_status is None, (
                "partial_replacement_linked must contribute nothing to the status fold"
            )
            assert _fold(hist.transitions) == expected
            assert hist.decision.status == expected

    async def test_writes_the_link_with_its_part_and_both_transitions(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="replaces one ruling"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "DEC-0001's projection ruling", RECORDER
        )
        old_hist = await store.history(old.decision_id)
        new_hist = await store.history(new.decision_id)
        assert "partial_replacement_linked" in [t.action for t in old_hist.transitions]
        assert "partial_replacement_linked" in [t.action for t in new_hist.transitions]
        assert [
            (link.from_id, link.to_id, link.part)
            for link in old_hist.links
            if link.kind == "PARTIALLY_SUPERSEDES"
        ] == [(new.decision_id, old.decision_id, "DEC-0001's projection ruling")]

    async def test_no_tier_symmetry_short_term_may_partially_replace_long_term(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-3.1a: FR-5.2a's "durable policy is never succeeded by working-tier
        records" is about whole replacement, which ENDS a decision's force. A
        short-term decision naming one long-term ruling it departed from ends
        nothing, so the cross-tier refusal `supersede` applies here does not."""
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record(_nd(scenario="working-tier departure"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "the timeout ruling", HUMAN
        )
        assert await _status(store, old.decision_id) == "current"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_long_term_target_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        """Authority follows `supplement` (I-2): mutating a long-term decision's
        relationships at all goes through the human gate (FR-5.2)."""
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="partial replacer"), HUMAN)
        with pytest.raises(AuthorityViolation):
            await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", actor)

    async def test_missing_decision_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        with pytest.raises(DecisionNotFound):
            await engine.partially_supersede(new.decision_id, uuid4(), "one ruling", RECORDER)
        old = await reach(engine, store, "short_term", "current")
        with pytest.raises(DecisionNotFound):
            await engine.partially_supersede(uuid4(), old.decision_id, "one ruling", RECORDER)

    @pytest.mark.parametrize("part", ["", "   ", "\n\t "])
    async def test_blank_part_refused_as_input_not_as_a_refusal(
        self, engine: LifecycleEngine, store: PostgresStore, part: str
    ) -> None:
        """FR-3.1a: a `part` naming nothing leaves the link **unreadable** by the
        human the prose exists for, so it is refused — but as input validation,
        not as one of FR-3.1b's three refusals, which reject statements that
        cannot be *true*. Hence `ValueError` (the type `changes()` already raises
        for a malformed argument), not `InvalidTransition`, and raised before
        anything is read or locked. Whitespace-only is blank: the string is
        stripped before testing, or `part="   "` would satisfy a bare emptiness
        check while telling a reader nothing."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        with pytest.raises(ValueError, match="part"):
            await engine.partially_supersede(new.decision_id, old.decision_id, part, RECORDER)
        hist = await store.history(old.decision_id)
        assert hist.links == []
        assert "partial_replacement_linked" not in [t.action for t in hist.transitions]

    async def test_stored_part_round_trips_stripped_of_its_edges(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Validation and storage must agree on what the value is (FR-3.1a). The
        blank-part refusal above tests `part.strip()`, so the stripped string is
        what the invariant ran against — persisting the unstripped one would
        leave every later reader (a diff, an export, a UI, a human comparing two
        records) looking at a value no check ever saw. Interior whitespace is
        untouched: the prose's shape is the caller's business."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "  the  projection ruling\n", RECORDER
        )
        hist = await store.history(old.decision_id)
        assert [p.part for p in hist.partial_replacers] == ["the  projection ruling"]
        assert [link.part for link in hist.links if link.kind == "PARTIALLY_SUPERSEDES"] == [
            "the  projection ruling"
        ]

    async def test_does_not_void_the_targets_open_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-4.3 voids open items when a decision leaves `current` OUTSIDE the
        gate. A partial replacement leaves it exactly where it was, so its
        pending promotion is still live — voiding it would discard human
        attention the decision is still eligible for."""
        old = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(old.decision_id, RECORDER, "promote me")
        assert item_id is not None
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", RECORDER)
        await engine.decline(item_id, HUMAN, "still resolvable")
        assert await _status(store, old.decision_id) == "not_promoted"


class TestPartialReplacementRefusals:
    """FR-3.1b: three refusals, and only three. Each rejects a statement that
    CANNOT BE TRUE — not one Binnacle merely dislikes — so each test names the
    impossibility rather than the rule."""

    async def test_self_replacement_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """To replace a ruling is for a LATER decision to take a different
        position on the question that ruling answered. A decision has no earlier
        ruling of its own to have replaced."""
        d = await reach(engine, store, "short_term", "current")
        with pytest.raises(InvalidTransition):
            await engine.partially_supersede(
                d.decision_id, d.decision_id, "its own ruling", RECORDER
            )
        hist = await store.history(d.decision_id)
        assert hist.links == []

    async def test_partial_refused_when_whole_already_recorded(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """B wholly replaces A, so no ruling of A is in force: there is nothing
        left for B to replace only SOME of."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="whole replacer"), RECORDER)
        await engine.supersede(new.decision_id, old.decision_id, RECORDER)
        with pytest.raises(InvalidTransition):
            await engine.partially_supersede(
                new.decision_id, old.decision_id, "one ruling", RECORDER
            )

    async def test_whole_refused_when_partial_already_recorded(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The SAME falsehood recorded in the other order (FR-3.1b: "refused in
        either order of recording"). B has already left some of A's rulings in
        force; it cannot also have replaced all of them. Without this direction
        the refusal is merely a race the caller can win by reordering two
        calls."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", RECORDER)
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, RECORDER)
        assert await _status(store, old.decision_id) == "current"

    async def test_partial_refused_when_whole_already_recorded_in_either_orientation(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-3.1b, second refusal, the orientation the first cut of this feature
        missed: B wholly replaces A, and now A is claimed to replace part of B.
        Impossible for an ordering reason rather than an in-force one — B wholly
        replacing A puts B after A, while A replacing part of B would put A after
        B. Both cannot hold, so orientation is not part of the test: any whole
        replacement between the pair refuses a partial one."""
        a = await reach(engine, store, "short_term", "current")
        b = await engine.record(_nd(scenario="decision B"), RECORDER)
        await engine.supersede(b.decision_id, a.decision_id, RECORDER)  # B wholly replaces A
        with pytest.raises(InvalidTransition):
            await engine.partially_supersede(
                a.decision_id, b.decision_id, "B's logging ruling", RECORDER
            )
        hist = await store.history(b.decision_id)
        assert [link.kind for link in hist.links] == ["SUPERSEDES"]

    async def test_whole_refused_when_partial_already_recorded_in_either_orientation(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The same orientation in the other order of recording: A already
        replaces part of B, and B is now claimed to wholly replace A. Refused
        for the same reason — the two claims order the pair in opposite
        directions."""
        a = await reach(engine, store, "short_term", "current")
        b = await engine.record(_nd(scenario="decision B"), RECORDER)
        await engine.partially_supersede(
            a.decision_id, b.decision_id, "B's logging ruling", RECORDER
        )
        with pytest.raises(InvalidTransition):
            await engine.supersede(b.decision_id, a.decision_id, RECORDER)
        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"

    async def test_whole_refused_when_partial_already_recorded_via_apply_item(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Same refusal through the queue door: a discovery-suggested supersede
        executed by a human is the same claim as a direct `supersede()` call, so
        it cannot be the way the forbidden pair gets written."""
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="partial replacer"), HUMAN)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", HUMAN)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "supersede", new.decision_id, old.decision_id, HUMAN, "suggested", 0.9
            )
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.apply_item(item_id, HUMAN)
        assert await _status(store, old.decision_id) == "current"

    async def test_whole_refused_when_partial_already_recorded_via_resolve_conflict(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Same refusal through the conflict door: declaring a winner executes
        that winner's own `supersede` over the loser (FR-5.4), so it is the same
        whole-replacement claim and cannot be the way the forbidden pair gets
        written either. The conflict item is left open for the human to resolve
        another way — through `refined`, or by accepting both."""
        winner = await reach(engine, store, "short_term", "current")
        loser = await reach(engine, store, "short_term", "current")
        await engine.partially_supersede(
            winner.decision_id, loser.decision_id, "one ruling", RECORDER
        )
        item_id = await _enqueue_conflict(store, winner.decision_id, loser.decision_id)
        with pytest.raises(InvalidTransition):
            await engine.resolve_conflict(item_id, HUMAN, winner_id=winner.decision_id)
        assert await _status(store, loser.decision_id) == "current"
        await engine.resolve_conflict(item_id, HUMAN, reason="both stand for now")

    async def test_mutual_partial_pair_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Replacement needs a ruling that WAS IN FORCE and a later decision
        taking a different position on it. In a reciprocal pair neither decision
        was ever in force before the other, so the relation is undefined rather
        than rare.

        No date appears anywhere in this test, deliberately (FR-3.1b): the
        reciprocal shape is itself the falsehood. A pair whose `decided_at`
        values differ is refused for exactly the same reason as one recorded in
        the same breath — gating on dates would reinstate the hole for every
        pair recorded out of order, and `decided_at` is caller-supplied
        (FR-1.7) anyway."""
        a = await engine.record(_nd(scenario="decision A"), RECORDER)
        b = await engine.record(_nd(scenario="decision B"), RECORDER)
        await engine.partially_supersede(
            a.decision_id, b.decision_id, "B's logging ruling", RECORDER
        )
        with pytest.raises(InvalidTransition):
            await engine.partially_supersede(
                b.decision_id, a.decision_id, "A's retry ruling", RECORDER
            )
        hist = await store.history(a.decision_id)
        assert [link.kind for link in hist.links] == ["PARTIALLY_SUPERSEDES"]

    async def test_distinct_parts_of_the_same_target_are_permitted(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The near miss: three refusals and ONLY three (FR-3.1b). Several later
        decisions each replacing a different ruling of one earlier decision is
        the ordinary case the feature exists for — all seven replacement
        relationships among the fleet's own records are of this shape — so
        nothing here may be refused."""
        old = await reach(engine, store, "short_term", "current")
        first = await engine.record(_nd(scenario="replaces the projection ruling"), RECORDER)
        second = await engine.record(_nd(scenario="replaces the retry ruling"), RECORDER)
        await engine.partially_supersede(
            first.decision_id, old.decision_id, "the projection ruling", RECORDER
        )
        await engine.partially_supersede(
            second.decision_id, old.decision_id, "the retry ruling", RECORDER
        )
        assert await _status(store, old.decision_id) == "current"
        hist = await store.history(old.decision_id)
        assert {p.part for p in hist.partial_replacers} == {
            "the projection ruling",
            "the retry ruling",
        }

    async def test_partial_replacement_in_both_directions_between_different_pairs(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The other near miss: the mutual-pair refusal is about ONE pair, not
        about a decision being on both sides of the relation. A decision that
        replaced part of an older one may itself have part of it replaced
        later — that is just a chain."""
        oldest = await engine.record(_nd(scenario="decision A"), RECORDER)
        middle = await engine.record(_nd(scenario="decision B"), RECORDER)
        newest = await engine.record(_nd(scenario="decision C"), RECORDER)
        await engine.partially_supersede(
            middle.decision_id, oldest.decision_id, "A's first ruling", RECORDER
        )
        await engine.partially_supersede(
            newest.decision_id, middle.decision_id, "B's first ruling", RECORDER
        )
        assert await _status(store, middle.decision_id) == "current"


class TestPartialReplacementReads:
    """FR-3.1c: a caller must be able to ask "is anything here still in force?"
    and get a true answer, so no read may collapse whole and partial replacement
    into one notion of replacement."""

    async def test_history_surfaces_partial_replacers_with_their_part(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="replaces one ruling"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "the projection ruling", RECORDER
        )
        hist = await store.history(old.decision_id)
        assert [(p.decision.decision_id, p.part) for p in hist.partial_replacers] == [
            (new.decision_id, "the projection ruling")
        ]

    async def test_history_never_reports_a_partial_replacer_as_a_successor(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The defect this feature exists to remove: a partial replacer in the
        successor chain reads as "this decision has fallen", which is false
        while it is still the authority for every ruling untouched. The
        supersession chains are whole replacement ONLY (FR-3.1a)."""
        old = await reach(engine, store, "short_term", "current")
        partial = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(
            partial.decision_id, old.decision_id, "one ruling", RECORDER
        )
        hist = await store.history(old.decision_id)
        assert hist.successors == []
        assert hist.supplements == []
        assert hist.conflicts == []
        assert [p.decision.decision_id for p in hist.partial_replacers] == [partial.decision_id]
        partial_hist = await store.history(partial.decision_id)
        assert partial_hist.predecessors == []

    async def test_declared_supersedes_projection_excludes_partial_replacement(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """`Decision.supersedes` (FR-6.8, fed by `get_decision`/`get_many`) is
        whole replacement. Folding a partial link into it would tell every
        caller of those reads that the target is finished."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", RECORDER)
        fetched = (await store.get_many([new.decision_id]))[0]
        assert fetched.supersedes == []
        assert fetched.supplements == []

    async def test_partially_replaced_decision_stays_in_current_status_reads(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-3.1a's consequence for FR-6.1: recording this as `supersede` would
        drop the decision out of every current-status query while the ruling it
        is most cited for still stands."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", RECORDER)
        page = await store.relevant(domains=["eng"], limit=100)
        assert old.decision_id in [item.id for item in page.items]

    async def test_export_carries_the_part(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-6.6 exports every link touching the selected decisions. A
        partial link exported without its `part` would be indistinguishable
        from one whose part was never recorded — which the schema forbids —
        so the export would not round-trip."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(
            new.decision_id, old.decision_id, "the projection ruling", RECORDER
        )
        bundle = await store.export_rows(domains=["eng"])
        partial = [link for link in bundle.links if link.kind == "PARTIALLY_SUPERSEDES"]
        assert [(link.from_id, link.to_id, link.part) for link in partial] == [
            (new.decision_id, old.decision_id, "the projection ruling")
        ]
        assert all(
            link.part is None for link in bundle.links if link.kind != "PARTIALLY_SUPERSEDES"
        )

    async def test_changes_feed_names_the_action_distinctly(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-6.5's feed distinguishes the two relations by action name alone —
        `partial_replacement_linked` is never `superseded` — which is what keeps
        an audit reader from reading one as the other."""
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="partial replacer"), RECORDER)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", RECORDER)
        rows = await store.changes(actions=["superseded"])
        assert rows == []
        rows = await store.changes(actions=["partial_replacement_linked"])
        assert {r[0].decision_id for r in rows} == {old.decision_id, new.decision_id}


# ===========================================================================
# supplement — no status change; human gate only when target is long_term
# ===========================================================================


class TestMatrixSupplement:
    @pytest.mark.parametrize("actor", [HUMAN, RECORDER, ENGINE_ACTOR])
    async def test_short_term_target_ungated(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="supplementary"), RECORDER)
        await engine.supplement(new.decision_id, old.decision_id, actor)
        assert await _status(store, old.decision_id) == "current"

    async def test_long_term_target_requires_human(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="supplementary"), HUMAN)
        await engine.supplement(new.decision_id, old.decision_id, HUMAN)
        assert await _status(store, old.decision_id) == "current"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_long_term_target_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        old = await reach(engine, store, "long_term", "current")
        new = await engine.record_long_term(_nd(scenario="supplementary"), HUMAN)
        with pytest.raises(AuthorityViolation):
            await engine.supplement(new.decision_id, old.decision_id, actor)

    async def test_writes_supplement_linked_both_sides(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="supplementary"), RECORDER)
        await engine.supplement(new.decision_id, old.decision_id, RECORDER)
        old_hist = await store.history(old.decision_id)
        new_hist = await store.history(new.decision_id)
        assert "supplement_linked" in [t.action for t in old_hist.transitions]
        assert "supplement_linked" in [t.action for t in new_hist.transitions]


# ===========================================================================
# reactivate — any actor; only from archived
# ===========================================================================


class TestMatrixReactivate:
    @pytest.mark.parametrize("prior_status", ["current", "not_promoted"])
    @pytest.mark.parametrize("actor", [HUMAN, RECORDER, ENGINE_ACTOR])
    async def test_restores_prior_status(
        self,
        engine: LifecycleEngine,
        store: PostgresStore,
        prior_status: str,
        actor: Actor,
    ) -> None:
        d = await reach(engine, store, "short_term", prior_status)
        await engine.archive([d.decision_id], ENGINE_ACTOR)
        await engine.reactivate(d.decision_id, actor)
        assert await _status(store, d.decision_id) == prior_status

    @pytest.mark.parametrize(
        ("tier", "status"),
        [
            ("short_term", "current"),
            ("short_term", "promoted"),
            ("short_term", "superseded"),
            ("short_term", "discarded"),
            ("long_term", "current"),
        ],
    )
    async def test_non_archived_refused(
        self, engine: LifecycleEngine, store: PostgresStore, tier: str, status: str
    ) -> None:
        d = await reach(engine, store, tier, status)
        with pytest.raises(InvalidTransition):
            await engine.reactivate(d.decision_id, HUMAN)


# ===========================================================================
# archive — engine or human; blocked by open items; all-or-nothing
# ===========================================================================


class TestMatrixArchive:
    @pytest.mark.parametrize("actor", [HUMAN, ENGINE_ACTOR])
    @pytest.mark.parametrize("status", ["current", "not_promoted"])
    async def test_succeeds(
        self, engine: LifecycleEngine, store: PostgresStore, status: str, actor: Actor
    ) -> None:
        d = await reach(engine, store, "short_term", status)
        count = await engine.archive([d.decision_id], actor)
        assert count == 1
        assert await _status(store, d.decision_id) == "archived"

    async def test_agent_refused(self, engine: LifecycleEngine, store: PostgresStore) -> None:
        d = await reach(engine, store, "short_term", "current")
        with pytest.raises(AuthorityViolation):
            await engine.archive([d.decision_id], RECORDER)

    @pytest.mark.parametrize(
        ("tier", "status"),
        [
            ("short_term", "promoted"),
            ("short_term", "superseded"),
            ("short_term", "discarded"),
            ("short_term", "archived"),
            ("long_term", "current"),
        ],
    )
    async def test_ineligible_status_refused(
        self, engine: LifecycleEngine, store: PostgresStore, tier: str, status: str
    ) -> None:
        d = await reach(engine, store, tier, status)
        with pytest.raises(InvalidTransition):
            await engine.archive([d.decision_id], ENGINE_ACTOR)

    async def test_open_items_block_archival(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.archive([d.decision_id], ENGINE_ACTOR)

    async def test_partial_failure_archives_nothing(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        ok = await reach(engine, store, "short_term", "current")
        bad = await reach(engine, store, "short_term", "discarded")
        with pytest.raises(InvalidTransition):
            await engine.archive([ok.decision_id, bad.decision_id], ENGINE_ACTOR)
        assert await _status(store, ok.decision_id) == "current"


# ===========================================================================
# apply_item — human always; kind in {link, supersede}
# ===========================================================================


class TestMatrixApplyItem:
    async def test_supersede_kind_human_succeeds(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="candidate successor"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "supersede", new.decision_id, old.decision_id, RECORDER, "looks similar", 0.9
            )
        assert item_id is not None
        await engine.apply_item(item_id, HUMAN)
        assert await _status(store, old.decision_id) == "superseded"

    async def test_link_kind_human_succeeds(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="candidate supplement"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "link", new.decision_id, old.decision_id, RECORDER, "related", 0.7
            )
        assert item_id is not None
        await engine.apply_item(item_id, HUMAN)
        old_hist = await store.history(old.decision_id)
        assert "supplement_linked" in [t.action for t in old_hist.transitions]
        assert await _status(store, old.decision_id) == "current"

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await engine.record(_nd(scenario="candidate"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "link", new.decision_id, old.decision_id, RECORDER, None, None
            )
        assert item_id is not None
        with pytest.raises(AuthorityViolation):
            await engine.apply_item(item_id, actor)

    async def test_wrong_kind_refused(self, engine: LifecycleEngine, store: PostgresStore) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.apply_item(item_id, HUMAN)

    async def test_stale_target_status_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """A 'supersede' suggestion fabricated directly against the store (as
        discovery would) against a target that has since gone terminal —
        reachable here because we bypassed the engine's own auto-void when
        creating the item."""
        old = await reach(engine, store, "short_term", "discarded")
        new = await engine.record(_nd(scenario="candidate"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "supersede", new.decision_id, old.decision_id, RECORDER, None, None
            )
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.apply_item(item_id, HUMAN)


# ===========================================================================
# dismiss_item — human always; record untouched
# ===========================================================================


class TestMatrixDismissItem:
    async def test_human_succeeds_and_leaves_decision_untouched(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        await engine.dismiss_item(item_id, HUMAN, "not relevant")
        assert await _status(store, d.decision_id) == "current"
        hist = await store.history(d.decision_id)
        assert "dismissed" in [t.action for t in hist.transitions]

    @pytest.mark.parametrize("actor", [RECORDER, ENGINE_ACTOR])
    async def test_non_human_refused(
        self, engine: LifecycleEngine, store: PostgresStore, actor: Actor
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(AuthorityViolation):
            await engine.dismiss_item(item_id, actor, "no")

    async def test_double_dismiss_raises_item_already_resolved(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        await engine.dismiss_item(item_id, HUMAN, "not relevant")
        with pytest.raises(ItemAlreadyResolved):
            await engine.dismiss_item(item_id, HUMAN, "again")


# ===========================================================================
# resolve_conflict — human always; item kind='conflict' required; exactly one
# of winner_id / refined / (nothing, with reason) per call.
# ===========================================================================


async def _enqueue_conflict(
    store: PostgresStore, subject_id: UUID, target_id: UUID, *, proposed_by: Actor = RECORDER
) -> int:
    """Fabricate an open `conflict` queue item directly against the store --
    the same pattern `TestMatrixApplyItem` uses for `link`/`supersede` items,
    standing in for what `discover()`'s `conflicts` classification would
    enqueue (exercised separately in tests/db/test_sweeps.py)."""
    async with store.transaction() as tx:
        item_id = await store.enqueue(
            tx, "conflict", subject_id, target_id, proposed_by, "looks contradictory", 0.85
        )
    assert item_id is not None
    return item_id


class TestMatrixResolveConflict:
    async def test_winner_path_supersedes_loser_and_resolves_item(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id)

        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "superseded"
        b_hist = await store.history(b.decision_id)
        supersedes_links = [
            link
            for link in b_hist.links
            if link.kind == "SUPERSEDES" and link.to_id == b.decision_id
        ]
        assert len(supersedes_links) == 1
        assert supersedes_links[0].from_id == a.decision_id
        with pytest.raises(ItemAlreadyResolved):
            await engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id)

    async def test_winner_path_voids_losers_open_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        loser_item_id = await engine.recommend(b.decision_id, RECORDER, "consider")
        assert loser_item_id is not None
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id)

        with pytest.raises(ItemAlreadyResolved):
            await engine.decline(loser_item_id, HUMAN, "too late")

    async def test_winner_path_refuses_cycle(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Mirrors `test_cycle_refused` at the engine level, not just the
        property walk's driver-side seq-ordering: `resolve_conflict`'s
        `winner_id` path reuses `_check_acyclic`, so declaring the
        ALREADY-superseded side the winner -- closing a cycle back through
        the very link that superseded it -- is refused with the same
        `InvalidTransition` a bare `supersede()` would raise, and nothing
        else changes."""
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        await engine.supersede(a.decision_id, b.decision_id, RECORDER)  # a supersedes b
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        with pytest.raises(InvalidTransition):
            # b winning over a would make b supersede a -- but a already
            # supersedes b, so this would close a cycle.
            await engine.resolve_conflict(item_id, HUMAN, winner_id=b.decision_id)

        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "superseded"
        open_items = await store.open_queue(kinds=["conflict"])
        assert any(v.item.item_id == item_id for v in open_items.items)

    async def test_non_human_refused(self, engine: LifecycleEngine, store: PostgresStore) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        with pytest.raises(AuthorityViolation):
            await engine.resolve_conflict(item_id, RECORDER, winner_id=a.decision_id)

    async def test_wrong_item_kind_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "current")
        item_id = await engine.recommend(d.decision_id, RECORDER, "why")
        assert item_id is not None
        with pytest.raises(InvalidTransition):
            await engine.resolve_conflict(item_id, HUMAN, reason="not relevant")

    async def test_winner_id_must_be_one_of_the_two_sides(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        stranger = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        with pytest.raises(InvalidResolution):
            await engine.resolve_conflict(item_id, HUMAN, winner_id=stranger.decision_id)

    async def test_winner_and_refined_both_given_raises_invalid_resolution(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        with pytest.raises(InvalidResolution):
            await engine.resolve_conflict(
                item_id, HUMAN, winner_id=a.decision_id, refined=_nd(scenario="both given")
            )

    async def test_neither_winner_nor_refined_without_reason_raises_invalid_resolution(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        with pytest.raises(InvalidResolution):
            await engine.resolve_conflict(item_id, HUMAN)

    async def test_lt_winner_discards_st_loser(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Ruling: a long-term winner over a short-term loser has no
        SUPERSEDES link available (FR-5.2a), but human authority already
        suffices to discard any short-term decision (FR-3.3) -- so the
        loser simply loses, discarded rather than superseded."""
        st_side = await reach(engine, store, "short_term", "current")
        lt_side = await reach(engine, store, "long_term", "current")
        stray_item_id = await engine.recommend(st_side.decision_id, RECORDER, "consider")
        assert stray_item_id is not None
        item_id = await _enqueue_conflict(store, lt_side.decision_id, st_side.decision_id)

        await engine.resolve_conflict(
            item_id, HUMAN, winner_id=lt_side.decision_id, reason="lt policy wins"
        )

        assert await _status(store, lt_side.decision_id) == "current"
        assert await _status(store, st_side.decision_id) == "discarded"
        st_hist = await store.history(st_side.decision_id)
        discarded = next(t for t in st_hist.transitions if t.action == "discarded")
        assert discarded.reason == "lt policy wins"
        with pytest.raises(ItemAlreadyResolved):
            await engine.decline(stray_item_id, HUMAN, "too late")

    async def test_lt_winner_discards_st_loser_falls_back_to_item_rationale(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        st_side = await reach(engine, store, "short_term", "current")
        lt_side = await reach(engine, store, "long_term", "current")
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx,
                "conflict",
                lt_side.decision_id,
                st_side.decision_id,
                RECORDER,
                "the discovery-supplied rationale",
                0.85,
            )
        assert item_id is not None

        await engine.resolve_conflict(item_id, HUMAN, winner_id=lt_side.decision_id)

        st_hist = await store.history(st_side.decision_id)
        discarded = next(t for t in st_hist.transitions if t.action == "discarded")
        assert discarded.reason == "the discovery-supplied rationale"

    async def test_st_winner_over_lt_loser_redirects_to_promote_refined(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Ruling: a short-term decision cannot outright beat a long-term one
        -- the only door into long-term change is the promotion gate."""
        st_side = await reach(engine, store, "short_term", "current")
        lt_side = await reach(engine, store, "long_term", "current")
        item_id = await _enqueue_conflict(store, lt_side.decision_id, st_side.decision_id)
        with pytest.raises(InvalidResolution, match="promote_refined"):
            await engine.resolve_conflict(item_id, HUMAN, winner_id=st_side.decision_id)
        assert await _status(store, lt_side.decision_id) == "current"
        assert await _status(store, st_side.decision_id) == "current"

    async def test_refined_consolidates_both_short_term_sides(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        stray_item_id = await engine.recommend(b.decision_id, RECORDER, "consider")
        assert stray_item_id is not None
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.resolve_conflict(
            item_id, HUMAN, refined=_nd(scenario="the reconciled decision")
        )

        assert await _status(store, a.decision_id) == "superseded"
        assert await _status(store, b.decision_id) == "superseded"
        # `b`'s own stray open item (unrelated to the conflict item itself)
        # is auto-voided by the same FR-4.3 rule `supersede()` uses.
        with pytest.raises(ItemAlreadyResolved):
            await engine.decline(stray_item_id, HUMAN, "too late")

        a_hist = await store.history(a.decision_id)
        successor_ids = {
            link.from_id
            for link in a_hist.links
            if link.kind == "SUPERSEDES" and link.to_id == a.decision_id
        }
        assert len(successor_ids) == 1
        refined_id = next(iter(successor_ids))
        refined = await store.get_decision(refined_id)
        assert refined is not None
        assert refined.tier == "short_term"
        assert refined.recorded_by == HUMAN
        assert sorted(refined.supersedes) == sorted([a.decision_id, b.decision_id])

    async def test_refined_forces_long_term_when_both_sides_are_long_term(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "long_term", "current")
        b = await reach(engine, store, "long_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.resolve_conflict(
            item_id, HUMAN, refined=_nd(scenario="the durable reconciliation")
        )

        assert await _status(store, a.decision_id) == "superseded"
        assert await _status(store, b.decision_id) == "superseded"
        a_hist = await store.history(a.decision_id)
        successor_ids = {
            link.from_id
            for link in a_hist.links
            if link.kind == "SUPERSEDES" and link.to_id == a.decision_id
        }
        refined_id = next(iter(successor_ids))
        refined_hist = await store.history(refined_id)
        # `recorded` + `promoted` mirror `record_long_term`'s own pair; the
        # trailing `superseded` entries are `_execute_supersede`'s own-side
        # log lines from consolidating each of the two conflict sides.
        assert [t.action for t in refined_hist.transitions][:2] == ["recorded", "promoted"]
        refined = await store.get_decision(refined_id)
        assert refined is not None
        assert refined.tier == "long_term"

    async def test_refined_mixed_tier_sides_redirects_to_promote_refined(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Ruling: `refined` cannot consolidate mixed-tier sides -- there is no
        existing mechanism for one decision to bridge tiers other than
        promotion, so this redirects to `promote_refined` rather than
        attempting (and failing) a cross-tier supersede."""
        st_side = await reach(engine, store, "short_term", "current")
        lt_side = await reach(engine, store, "long_term", "current")
        item_id = await _enqueue_conflict(store, lt_side.decision_id, st_side.decision_id)
        with pytest.raises(InvalidResolution, match="promote_refined"):
            await engine.resolve_conflict(
                item_id, HUMAN, refined=_nd(scenario="cannot bridge tiers")
            )
        assert await _status(store, lt_side.decision_id) == "current"
        assert await _status(store, st_side.decision_id) == "current"

    async def test_accept_path_links_and_transitions_both_sides_without_status_change(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.resolve_conflict(
            item_id, HUMAN, reason="both stand, contradiction acknowledged"
        )

        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"

        a_hist = await store.history(a.decision_id)
        b_hist = await store.history(b.decision_id)
        assert "conflict_accepted" in [t.action for t in a_hist.transitions]
        assert "conflict_accepted" in [t.action for t in b_hist.transitions]
        accepted = next(t for t in a_hist.transitions if t.action == "conflict_accepted")
        assert accepted.reason == "both stand, contradiction acknowledged"
        assert accepted.new_status is None

        assert [d.decision_id for d in a_hist.conflicts] == [b.decision_id]
        assert [d.decision_id for d in b_hist.conflicts] == [a.decision_id]

    async def test_apply_item_refuses_conflict_item(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        with pytest.raises(InvalidTransition):
            await engine.apply_item(item_id, HUMAN)
        # The refusal rolled back its whole transaction -- the item is still
        # open, resolvable through the right door.
        await engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id)
        assert await _status(store, b.decision_id) == "superseded"

    async def test_dismiss_item_still_works_on_conflict_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        await engine.dismiss_item(item_id, HUMAN, "false positive")

        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"
        a_hist = await store.history(a.decision_id)
        assert "dismissed" in [t.action for t in a_hist.transitions]

    async def test_double_accept_after_forced_rediscovery_is_a_safe_link_noop(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """A second `conflict` item for the SAME pair (as a forced
        rediscovery might produce -- `idx_queue_dedup` only blocks
        concurrently-OPEN items, so a new one is legal once the first
        resolves) can be accepted again safely: `insert_link`'s own
        idempotency makes the second `CONFLICTS_WITH` insert a no-op, even
        though the second `conflict_accepted` transition pair is appended --
        harmless, append-only history, not a correctness problem."""
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        first_item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        await engine.resolve_conflict(first_item_id, HUMAN, reason="first look: both stand")

        second_item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        await engine.resolve_conflict(second_item_id, HUMAN, reason="re-confirmed: both stand")

        a_hist = await store.history(a.decision_id)
        b_hist = await store.history(b.decision_id)
        conflicts_links = [link for link in a_hist.links if link.kind == "CONFLICTS_WITH"]
        assert len(conflicts_links) == 1
        assert [d.decision_id for d in a_hist.conflicts] == [b.decision_id]
        assert [d.decision_id for d in b_hist.conflicts] == [a.decision_id]
        accepted = [t for t in a_hist.transitions if t.action == "conflict_accepted"]
        assert len(accepted) == 2

    async def test_concurrent_resolve_conflict_on_same_item_only_one_wins(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Mirrors `test_promote_vs_supersede_race`: two concurrent calls
        resolving the SAME conflict item must not both succeed -- I-1's
        guarded `resolve_item` UPDATE (serialized behind the pre-locked
        decision rows) lets exactly one commit; the loser sees
        `ItemAlreadyResolved`."""
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)

        results = await asyncio.gather(
            engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id),
            engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id),
            return_exceptions=True,
        )

        outcomes = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(outcomes) == 1, f"expected exactly one success, got {results!r}"
        assert len(errors) == 1, f"expected exactly one failure, got {results!r}"
        assert isinstance(errors[0], ItemAlreadyResolved), (
            f"expected ItemAlreadyResolved, got {errors[0]!r}"
        )
        assert await _status(store, b.decision_id) == "superseded"

    async def test_resolve_conflict_winner_vs_concurrent_supersede_of_loser_race(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Mirrors `test_promote_vs_supersede_race`: `resolve_conflict`
        declaring `a` the winner over `b` races a DIRECT `supersede()` also
        targeting `b` -- one must win and commit, the other loses with a
        typed error, never both, never a partial write."""
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        rival = await engine.record(_nd(scenario="rival successor"), RECORDER)

        results = await asyncio.gather(
            engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id),
            engine.supersede(rival.decision_id, b.decision_id, RECORDER),
            return_exceptions=True,
        )

        outcomes = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(outcomes) == 1, f"expected exactly one success, got {results!r}"
        assert len(errors) == 1, f"expected exactly one failure, got {results!r}"
        assert isinstance(errors[0], InvalidTransition), (
            f"expected InvalidTransition, got {errors[0]!r}"
        )

        hist = await store.history(b.decision_id)
        assert hist.decision.status == "superseded"
        assert _fold(hist.transitions) == hist.decision.status


# ===========================================================================
# Property test (Step 2): a random legal walk, then I-1 fold + content check.
# ===========================================================================


class _Tracked:
    __slots__ = (
        "content",
        "decision_id",
        "open_promote_item",
        "pre_archive_status",
        "recorded_by",
        "seq",
        "status",
        "tier",
    )

    def __init__(
        self,
        decision_id: UUID,
        tier: str,
        status: str,
        recorded_by: Actor,
        seq: int,
        content: dict[str, Any],
    ) -> None:
        self.decision_id = decision_id
        self.tier = tier
        self.status = status
        self.recorded_by = recorded_by
        self.seq = seq
        self.open_promote_item: int | None = None
        self.pre_archive_status: str | None = None
        self.content = content


async def test_property_random_walk(engine: LifecycleEngine, store: PostgresStore) -> None:
    """>=200 acts across >=30 decisions, including promotions, refinements,
    supersedes, archivals, and conflict resolutions — asserting I-1
    (status == fold(transitions)) and content immutability hold for every
    decision at the end.

    Every act attempted here is chosen to be legal FOR THE TEST DRIVER'S OWN
    tracked state — an exception from the engine mid-walk is a genuine bug
    (the driver's tracked state and the engine's state-machine understanding
    have diverged), so nothing here is wrapped in `pytest.raises`.
    """
    rng = random.Random(20260903)
    pool: list[_Tracked] = []
    # (side_a, side_b, item_id) for currently-open `conflict` items. Both
    # sides are held OUT of every other candidate generator below while a
    # conflict is open (see `in_open_conflict`) -- a side going stale
    # (discarded/superseded/archived by an unrelated act) while still
    # referenced by an open conflict item is a real, already-covered
    # scenario (`TestMatrixApplyItem.test_stale_target_status_refused`'s
    # `resolve_conflict` analogue), but it would make THIS driver's simple
    # tracked-state model diverge from engine reality, which the module
    # docstring above rules out for the walk.
    open_conflicts: list[tuple[_Tracked, _Tracked, int]] = []
    seq_counter = 0
    acts_run = 0
    target_acts = 220
    min_pool = 30

    async def do_record() -> None:
        nonlocal seq_counter
        actor = rng.choice([HUMAN, RECORDER])
        scenario = f"walk-scenario-{seq_counter}"
        d = await engine.record(_nd(scenario=scenario), actor)
        content = await _snapshot(store, d.decision_id)
        pool.append(_Tracked(d.decision_id, "short_term", "current", actor, seq_counter, content))
        seq_counter += 1

    async def do_recommend(d: _Tracked) -> None:
        actor = rng.choice([HUMAN, RECORDER, ENGINE_ACTOR])
        item_id = await engine.recommend(d.decision_id, actor, "walk-reason")
        if d.status == "archived":
            assert d.pre_archive_status is not None
            d.status = d.pre_archive_status
            d.pre_archive_status = None
        d.open_promote_item = item_id

    async def do_promote(d: _Tracked) -> None:
        nonlocal seq_counter
        assert d.open_promote_item is not None
        lt = await engine.promote(d.open_promote_item, HUMAN)
        d.status = "promoted"
        d.open_promote_item = None
        content = await _snapshot(store, lt.decision_id)
        pool.append(_Tracked(lt.decision_id, "long_term", "current", HUMAN, seq_counter, content))
        seq_counter += 1

    async def do_promote_refined(sources: list[_Tracked]) -> None:
        nonlocal seq_counter
        scenario = f"walk-refined-{seq_counter}"
        lt = await engine.promote_refined(
            [s.decision_id for s in sources], _nd(scenario=scenario), HUMAN
        )
        for s in sources:
            s.status = "promoted"
            s.open_promote_item = None
        content = await _snapshot(store, lt.decision_id)
        pool.append(_Tracked(lt.decision_id, "long_term", "current", HUMAN, seq_counter, content))
        seq_counter += 1

    async def do_decline(d: _Tracked) -> None:
        assert d.open_promote_item is not None
        await engine.decline(d.open_promote_item, HUMAN, "walk-decline")
        d.status = "not_promoted"
        d.open_promote_item = None

    async def do_discard(d: _Tracked) -> None:
        actor = d.recorded_by if d.status == "current" and rng.random() < 0.5 else HUMAN
        await engine.discard(d.decision_id, actor, "walk-discard")
        d.status = "discarded"
        d.open_promote_item = None

    async def do_supersede(old: _Tracked, new: _Tracked) -> None:
        actor = HUMAN if old.tier == "long_term" else rng.choice([HUMAN, RECORDER, ENGINE_ACTOR])
        await engine.supersede(new.decision_id, old.decision_id, actor)
        old.status = "superseded"
        old.open_promote_item = None

    async def do_supplement(old: _Tracked, new: _Tracked) -> None:
        actor = HUMAN if old.tier == "long_term" else rng.choice([HUMAN, RECORDER, ENGINE_ACTOR])
        await engine.supplement(new.decision_id, old.decision_id, actor)

    async def do_partially_supersede(old: _Tracked, new: _Tracked) -> None:
        actor = HUMAN if old.tier == "long_term" else rng.choice([HUMAN, RECORDER, ENGINE_ACTOR])
        await engine.partially_supersede(
            new.decision_id, old.decision_id, f"ruling of walk-{old.seq}", actor
        )
        # Tracked status deliberately NOT touched: FR-3.1a says this act moves
        # no status, so the final I-1 check below is what proves it -- if
        # `partial_replacement_linked` ever started contributing to the fold,
        # every decision this act touched would diverge from the driver.

    async def do_archive(d: _Tracked) -> None:
        actor = rng.choice([HUMAN, ENGINE_ACTOR])
        await engine.archive([d.decision_id], actor)
        d.pre_archive_status = d.status
        d.status = "archived"

    async def do_reactivate(d: _Tracked) -> None:
        actor = rng.choice([HUMAN, RECORDER, ENGINE_ACTOR])
        await engine.reactivate(d.decision_id, actor)
        assert d.pre_archive_status is not None
        d.status = d.pre_archive_status
        d.pre_archive_status = None

    async def do_seed_conflict(a: _Tracked, b: _Tracked) -> None:
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "conflict", a.decision_id, b.decision_id, ENGINE_ACTOR, "walk-conflict", 0.8
            )
        assert item_id is not None
        open_conflicts.append((a, b, item_id))

    async def do_resolve_conflict(pair: tuple[_Tracked, _Tracked, int]) -> None:
        a, b, item_id = pair
        open_conflicts.remove(pair)
        # winner/accept only -- `refined` mints a new decision whose id
        # `resolve_conflict` doesn't return, so tracking its content/tier for
        # the I-1/I-3 checks below would need a re-fetch; both existing paths
        # already exercise `conflict_accepted` and the winner-side supersede
        # under randomized interleaving, which is what this extension is for.
        #
        # The winner must be the higher-seq (newer) side: every OTHER
        # supersede edge in this walk is newer-over-older by construction
        # (`do_supersede`'s own `newer_same_tier` filter), which is what
        # keeps the whole graph acyclic without ever needing
        # `_check_acyclic` to reject a driver-chosen act. A lower-seq winner
        # here would be free to close a cycle through edges `do_supersede`
        # created elsewhere -- a genuine `InvalidTransition` the driver
        # can't distinguish from a real bug, so it's excluded by construction
        # instead.
        winner_paths = ["winner_a", "accept"] if a.seq > b.seq else ["winner_b", "accept"]
        path = rng.choice(winner_paths)
        if path == "winner_a":
            await engine.resolve_conflict(item_id, HUMAN, winner_id=a.decision_id)
            b.status = "superseded"
            b.open_promote_item = None
        elif path == "winner_b":
            await engine.resolve_conflict(item_id, HUMAN, winner_id=b.decision_id)
            a.status = "superseded"
            a.open_promote_item = None
        else:
            await engine.resolve_conflict(item_id, HUMAN, reason="walk-accept")

    while acts_run < target_acts or len(pool) < min_pool:
        # Both sides of a still-open conflict item are held out of every OTHER
        # candidate generator below -- an unrelated act changing one side's
        # status while the conflict item still references it would make
        # `do_resolve_conflict`'s later winner_id attempt diverge from engine
        # reality (see `open_conflicts`' own comment above).
        in_open_conflict = {t.decision_id for a, b, _ in open_conflicts for t in (a, b)}

        candidates: list[Callable[[], Awaitable[None]]] = [do_record]
        for d in pool:
            if d.decision_id in in_open_conflict:
                continue
            if (
                d.tier == "short_term"
                and d.status in ("current", "not_promoted", "archived")
                and (d.open_promote_item is None)
            ):
                candidates.append(lambda d=d: do_recommend(d))
            if d.open_promote_item is not None:
                candidates.append(lambda d=d: do_promote(d))
                candidates.append(lambda d=d: do_decline(d))
            if d.tier == "short_term" and d.status in ("current", "not_promoted", "archived"):
                candidates.append(lambda d=d: do_discard(d))
            if d.tier == "short_term" and d.status == "archived":
                candidates.append(lambda d=d: do_reactivate(d))
            if (
                d.tier == "short_term"
                and d.status in ("current", "not_promoted")
                and d.open_promote_item is None
            ):
                candidates.append(lambda d=d: do_archive(d))

        # supersede/supplement: newer-supersedes-older (by seq) keeps the graph
        # acyclic by construction; same-tier only (FR-5.2a).
        supersedable = [
            d
            for d in pool
            if d.decision_id not in in_open_conflict
            and (
                (d.tier == "short_term" and d.status in ("current", "not_promoted"))
                or (d.tier == "long_term" and d.status == "current")
            )
        ]
        for old in supersedable:
            newer_same_tier = [
                n
                for n in pool
                if n.tier == old.tier
                and n.seq > old.seq
                and n is not old
                and n.decision_id not in in_open_conflict
            ]
            if newer_same_tier:
                new = rng.choice(newer_same_tier)
                candidates.append((lambda old=old, new=new: do_supersede(old, new)))

        # supplement never changes status (no gate at all beyond long-term
        # authority), so it's safe to sample from the whole pool regardless
        # of any open conflict.
        if len(pool) >= 2:
            for _ in range(min(5, len(pool))):
                old, new = rng.sample(pool, 2)
                candidates.append((lambda old=old, new=new: do_supplement(old, new)))

        # partially_supersede changes no status either (FR-3.1a), but unlike
        # supplement it has refusals (FR-3.1b), so the driver must only ever
        # offer pairs that cannot hit one. `promoted`/`discarded` targets give
        # that by construction: both are terminal, so no SUPERSEDES edge can
        # point at them now (every act that writes one requires a
        # current/not_promoted target) or ever later -- which rules out the
        # whole-and-partial refusal in both orders of recording, including via
        # a later `do_supersede`/`do_resolve_conflict` choosing the same pair.
        # Taking `new` strictly newer by seq rules out the other two: a
        # decision is never its own partial replacer, and every partial edge
        # pointing newer -> older makes a reciprocal pair unreachable.
        partial_targets = [d for d in pool if d.status in ("promoted", "discarded")]
        for old in partial_targets:
            newer = [n for n in pool if n.seq > old.seq]
            if newer:
                new = rng.choice(newer)
                candidates.append((lambda old=old, new=new: do_partially_supersede(old, new)))

        eligible_sources = [
            d
            for d in pool
            if d.tier == "short_term"
            and d.status in ("current", "not_promoted")
            and d.decision_id not in in_open_conflict
        ]
        if eligible_sources:
            k = rng.randint(1, min(3, len(eligible_sources)))
            sources = rng.sample(eligible_sources, k)
            candidates.append(lambda sources=sources: do_promote_refined(sources))

        # conflicts: seed a new open item between two current, same-tier,
        # not-already-in-conflict decisions; resolve any already-open one
        # (winner either direction, or accept).
        conflict_eligible = [
            d
            for d in pool
            if d.status == "current"
            and d.open_promote_item is None
            and d.decision_id not in in_open_conflict
        ]
        same_tier_pairs = [
            (d1, d2)
            for i, d1 in enumerate(conflict_eligible)
            for d2 in conflict_eligible[i + 1 :]
            if d1.tier == d2.tier
        ]
        if same_tier_pairs:
            pair_ab = rng.choice(same_tier_pairs)
            candidates.append(lambda pair_ab=pair_ab: do_seed_conflict(*pair_ab))
        for open_pair in open_conflicts:
            candidates.append(lambda open_pair=open_pair: do_resolve_conflict(open_pair))

        action = rng.choice(candidates)
        await action()
        acts_run += 1

    # Any conflict item still open at the end is fine left as-is: pendingness
    # lives only in `queue` rows (I-4) and never affects a decision's status
    # or content, so the fold/content checks below are unaffected by it.

    assert acts_run >= 200
    assert len(pool) >= 30

    for tracked in pool:
        hist = await store.history(tracked.decision_id)
        assert hist.decision.status == tracked.status, (
            f"tracked status {tracked.status!r} != stored status {hist.decision.status!r} "
            f"for {tracked.decision_id}"
        )
        assert _fold(hist.transitions) == tracked.status, (
            f"fold(transitions) != decisions.status for {tracked.decision_id} (I-1 violated)"
        )
        assert hist.decision.tier == tracked.tier
        assert _content_snapshot(hist.decision) == tracked.content, (
            f"content columns mutated for {tracked.decision_id} (I-3 violated)"
        )


# ===========================================================================
# Targeted tests (Step 3)
# ===========================================================================


class TestTargeted:
    async def test_promote_refined_multi_source_consolidation(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        s1 = await engine.record(_nd(scenario="service A retry policy"), RECORDER)
        s2 = await engine.record(_nd(scenario="service B retry policy"), RECORDER)
        refined = await engine.promote_refined(
            [s1.decision_id, s2.decision_id],
            _nd(scenario="general retry policy for all remote calls"),
            HUMAN,
        )
        assert refined.tier == "long_term"
        assert refined.recorded_by == HUMAN

        hist = await store.history(refined.decision_id)
        promoted_from = [link.to_id for link in hist.links if link.kind == "PROMOTED_FROM"]
        assert sorted(promoted_from) == sorted([s1.decision_id, s2.decision_id])

        for source in (s1, s2):
            assert await _status(store, source.decision_id) == "promoted"
            src_hist = await store.history(source.decision_id)
            promoted_transitions = [t for t in src_hist.transitions if t.action == "promoted"]
            assert len(promoted_transitions) == 1
            assert promoted_transitions[0].payload is not None
            assert promoted_transitions[0].payload["refined"] is True

    async def test_pending_lt_claim_executes_at_gate_with_from_lt_copy(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt_target = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        source = await engine.record(
            _nd(
                scenario="agent claims this supersedes durable policy",
                supersedes=[lt_target.decision_id],
            ),
            RECORDER,
        )
        # Declaring supersession of a long-term target files a pending claim,
        # not an immediate link (I-2) — the target is untouched so far.
        assert await _status(store, lt_target.decision_id) == "current"

        item_id = await engine.recommend(source.decision_id, RECORDER, "promote me")
        assert item_id is not None
        lt_copy = await engine.promote(item_id, HUMAN)

        assert await _status(store, lt_target.decision_id) == "superseded"
        target_hist = await store.history(lt_target.decision_id)
        supersedes_links = [
            link
            for link in target_hist.links
            if link.kind == "SUPERSEDES" and link.to_id == lt_target.decision_id
        ]
        assert len(supersedes_links) == 1
        assert supersedes_links[0].from_id == lt_copy.decision_id
        assert supersedes_links[0].from_id != source.decision_id

    async def test_record_long_term_executes_declared_supersedes(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt_old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        other = await engine.record(_nd(scenario="unrelated candidate"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "link", lt_old.decision_id, other.decision_id, RECORDER, "maybe related", 0.5
            )
        assert item_id is not None
        new = await engine.record_long_term(
            _nd(scenario="new durable policy", supersedes=[lt_old.decision_id]), HUMAN
        )
        assert await _status(store, lt_old.decision_id) == "superseded"
        with pytest.raises(ItemAlreadyResolved):
            await engine.apply_item(item_id, HUMAN)
        voided = {
            t.payload["item_id"]
            for t in (await store.history(lt_old.decision_id)).transitions
            if t.action == "voided" and t.payload is not None
        }
        assert item_id in voided
        hist = await store.history(lt_old.decision_id)
        links = [link for link in hist.links if link.kind == "SUPERSEDES"]
        assert [(link.from_id, link.to_id) for link in links] == [
            (new.decision_id, lt_old.decision_id)
        ]

    async def test_record_long_term_executes_declared_supplements(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt_old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        new = await engine.record_long_term(
            _nd(scenario="added detail", supplements=[lt_old.decision_id]), HUMAN
        )
        assert await _status(store, lt_old.decision_id) == "current"
        hist = await store.history(lt_old.decision_id)
        links = [link for link in hist.links if link.kind == "SUPPLEMENTS"]
        assert [(link.from_id, link.to_id) for link in links] == [
            (new.decision_id, lt_old.decision_id)
        ]

    async def test_record_long_term_refuses_short_term_supersedes_target(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        st = await engine.record(_nd(scenario="short-term target"), RECORDER)
        new_id = uuid4()
        with pytest.raises(InvalidTransition):
            await engine.record_long_term(
                _nd(decision_id=new_id, supersedes=[st.decision_id]), HUMAN
            )
        assert await store.get_decision(new_id) is None
        assert await _status(store, st.decision_id) == "current"

    async def test_record_long_term_unknown_declared_target_raises(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        new_id = uuid4()
        with pytest.raises(DecisionNotFound):
            await engine.record_long_term(_nd(decision_id=new_id, supersedes=[uuid4()]), HUMAN)
        assert await store.get_decision(new_id) is None

    async def test_record_long_term_identical_retry_with_declared_relations(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        lt_old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        fixed_id = uuid4()
        nd = _nd(decision_id=fixed_id, scenario="new", supersedes=[lt_old.decision_id])
        first = await engine.record_long_term(nd, HUMAN)
        before = [len((await store.history(i)).transitions) for i in (lt_old.decision_id, fixed_id)]
        second = await engine.record_long_term(nd, HUMAN)
        assert first.decision_id == second.decision_id == fixed_id
        after = [len((await store.history(i)).transitions) for i in (lt_old.decision_id, fixed_id)]
        assert after == before

    async def test_promote_refined_executes_declared_relations(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        source = await engine.record(_nd(scenario="short-term source"), RECORDER)
        lt_old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        lt_other = await engine.record_long_term(_nd(scenario="related durable policy"), HUMAN)
        refined = await engine.promote_refined(
            [source.decision_id],
            _nd(
                scenario="refined policy",
                supersedes=[lt_old.decision_id],
                supplements=[lt_other.decision_id],
            ),
            HUMAN,
        )
        assert await _status(store, lt_old.decision_id) == "superseded"
        assert await _status(store, lt_other.decision_id) == "current"
        assert await _status(store, source.decision_id) == "promoted"
        old_links = (await store.history(lt_old.decision_id)).links
        assert [(link.from_id, link.to_id) for link in old_links if link.kind == "SUPERSEDES"] == [
            (refined.decision_id, lt_old.decision_id)
        ]
        other_links = (await store.history(lt_other.decision_id)).links
        assert [
            (link.from_id, link.to_id) for link in other_links if link.kind == "SUPPLEMENTS"
        ] == [(refined.decision_id, lt_other.decision_id)]

    async def test_promote_refined_refused_declared_target_rolls_back_all(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        source = await engine.record(_nd(scenario="short-term source"), RECORDER)
        dead = await reach(engine, store, "long_term", "superseded")
        refined_id = uuid4()
        with pytest.raises(InvalidTransition):
            await engine.promote_refined(
                [source.decision_id],
                _nd(decision_id=refined_id, scenario="refined", supersedes=[dead.decision_id]),
                HUMAN,
            )
        assert await _status(store, source.decision_id) == "current"
        hist = await store.history(source.decision_id)
        assert not [link for link in hist.links if link.kind == "PROMOTED_FROM"]
        assert await store.get_decision(refined_id) is None

    async def test_promote_refined_declared_target_also_claimed_supersedes_once(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt_old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        source = await engine.record(
            _nd(scenario="source claims supersession", supersedes=[lt_old.decision_id]), RECORDER
        )
        refined = await engine.promote_refined(
            [source.decision_id],
            _nd(scenario="refined", supersedes=[lt_old.decision_id]),
            HUMAN,
        )
        assert await _status(store, lt_old.decision_id) == "superseded"
        hist = await store.history(lt_old.decision_id)
        links = [link for link in hist.links if link.kind == "SUPERSEDES"]
        assert [(link.from_id, link.to_id) for link in links] == [
            (refined.decision_id, lt_old.decision_id)
        ]
        assert [t.action for t in hist.transitions].count("superseded") == 1

    async def test_cross_tier_supersede_refused_short_term_old_long_term_new(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "short_term", "current")
        new = await reach(engine, store, "long_term", "current")
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, HUMAN)

    async def test_cross_tier_supersede_refused_long_term_old_short_term_new(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "long_term", "current")
        new = await reach(engine, store, "short_term", "current")
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, HUMAN)

    async def test_cycle_refused(self, engine: LifecycleEngine, store: PostgresStore) -> None:
        a = await engine.record(_nd(scenario="decision A"), RECORDER)
        b = await engine.record(_nd(scenario="decision B"), RECORDER)
        await engine.supersede(a.decision_id, b.decision_id, RECORDER)  # A supersedes B
        with pytest.raises(InvalidTransition):
            await engine.supersede(b.decision_id, a.decision_id, RECORDER)  # B supersedes A

    async def test_concurrent_supersedes_on_disjoint_decisions_do_not_exhaust_pool(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """`_check_acyclic`'s walk must run on the act's OWN transaction
        connection, not borrow a second pooled one — `PostgresStore`'s pool is
        `max_size=4`, so N >= pool-size fully independent, disjoint concurrent
        `supersede()` calls would each hold one connection (via their own
        `transaction()`) and then block forever waiting for a second one to run
        the acyclicity check, since every other concurrent call is doing the
        same thing. Nothing here contends on a row lock (every pair is
        disjoint), so this isolates pool exhaustion specifically — a hang here
        means `wait_for` times out instead of the test merely being slow."""
        pairs = []
        for _ in range(6):
            old = await engine.record(_nd(scenario="disjoint old"), RECORDER)
            new = await engine.record(_nd(scenario="disjoint new"), RECORDER)
            pairs.append((old, new))

        async def supersede_pair(old: Decision, new: Decision) -> None:
            await engine.supersede(new.decision_id, old.decision_id, RECORDER)

        await asyncio.wait_for(
            asyncio.gather(*(supersede_pair(old, new) for old, new in pairs)),
            timeout=10,
        )

        for old, _new in pairs:
            assert await _status(store, old.decision_id) == "superseded"

    async def test_concurrent_reactivates_on_disjoint_decisions_do_not_exhaust_pool(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """`_restored_status`'s transition-log read must also run on the act's
        OWN transaction connection (reached from `reactivate()` directly and
        from `recommend()`'s implicit-reactivation path) — the same
        pool-exhaustion shape as the supersede case above: N >= pool-size fully
        independent concurrent `reactivate()` calls on disjoint archived
        decisions would each hold one connection (via their own
        `transaction()`) and then block forever waiting for a second one to
        read their own transition log, since every other concurrent call is
        doing the same thing."""
        decisions = [await reach(engine, store, "short_term", "archived") for _ in range(6)]

        async def reactivate_one(d: Decision) -> None:
            await engine.reactivate(d.decision_id, RECORDER)

        await asyncio.wait_for(
            asyncio.gather(*(reactivate_one(d) for d in decisions)),
            timeout=10,
        )

        for d in decisions:
            assert await _status(store, d.decision_id) == "current"

    async def test_concurrent_partial_replacements_on_overlapping_pairs(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """`partially_supersede`'s FR-3.1b refusals read existing links, and that
        read must run on the act's OWN transaction connection: `PostgresStore`'s
        pool is `max_size=4`, so N >= pool-size concurrent calls that each
        borrowed a second pooled connection mid-transaction would all block
        forever waiting for one (`PoolTimeout`, or a hang this `wait_for`
        surfaces as a timeout) — the same failure this repo already hit with
        `_check_acyclic` and `_restored_status`.

        The pairs OVERLAP on purpose (every call targets the same decision), so
        this exercises row-lock contention and pool pressure together: all six
        calls serialize on the target's lock, and none of them is refused (six
        decisions each replacing a different ruling of one earlier decision is
        the ordinary case, FR-3.1b). Final state must be consistent: the target
        keeps its status, its status still equals the fold of its log (I-1), and
        every replacement landed exactly once."""
        old = await reach(engine, store, "short_term", "current")
        replacers = [
            await engine.record(_nd(scenario=f"replaces ruling {i}"), RECORDER) for i in range(6)
        ]

        async def replace_part(index: int, replacer: Decision) -> None:
            await engine.partially_supersede(
                replacer.decision_id, old.decision_id, f"ruling {index}", RECORDER
            )

        await asyncio.wait_for(
            asyncio.gather(*(replace_part(i, r) for i, r in enumerate(replacers))),
            timeout=10,
        )

        hist = await store.history(old.decision_id)
        assert hist.decision.status == "current"
        assert _fold(hist.transitions) == hist.decision.status
        assert {p.decision.decision_id for p in hist.partial_replacers} == {
            r.decision_id for r in replacers
        }
        assert {p.part for p in hist.partial_replacers} == {f"ruling {i}" for i in range(6)}

    async def test_reciprocal_partial_replacement_race_leaves_one_direction(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The mutual-pair refusal (FR-3.1b) under concurrency: two opposite
        `partially_supersede` calls on the same pair, issued at once. I-1's
        row-lock serialization means they cannot both read "no reciprocal link
        exists" and both write one — exactly one commits, the other is refused,
        and the stored pair is never reciprocal (which is the state the refusal
        exists to keep out of the store, not merely the call it rejects)."""
        a = await engine.record(_nd(scenario="decision A"), RECORDER)
        b = await engine.record(_nd(scenario="decision B"), RECORDER)

        results = await asyncio.wait_for(
            asyncio.gather(
                engine.partially_supersede(a.decision_id, b.decision_id, "B's ruling", RECORDER),
                engine.partially_supersede(b.decision_id, a.decision_id, "A's ruling", RECORDER),
                return_exceptions=True,
            ),
            timeout=10,
        )

        outcomes = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(outcomes) == 1, f"expected exactly one success, got {results!r}"
        assert isinstance(errors[0], InvalidTransition), (
            f"expected InvalidTransition for the loser, got {errors[0]!r}"
        )
        hist = await store.history(a.decision_id)
        partial = [link for link in hist.links if link.kind == "PARTIALLY_SUPERSEDES"]
        assert len(partial) == 1, f"the stored pair is reciprocal: {partial!r}"
        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"

    async def test_promote_vs_supersede_race(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Two concurrent acts on the same decision: one must win and commit,
        the other must lose with InvalidTransition (never a partial write, never
        both succeeding) — I-1's row-lock serialization guarantee."""
        d = await engine.record(_nd(scenario="contested decision"), RECORDER)
        item_id = await engine.recommend(d.decision_id, RECORDER, "promote me")
        assert item_id is not None
        successor = await engine.record(_nd(scenario="rival successor"), RECORDER)

        results = await asyncio.gather(
            engine.promote(item_id, HUMAN),
            engine.supersede(successor.decision_id, d.decision_id, RECORDER),
            return_exceptions=True,
        )

        outcomes = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(outcomes) == 1, f"expected exactly one success, got {results!r}"
        assert len(errors) == 1, f"expected exactly one failure, got {results!r}"
        # promote wins -> supersede finds the source `promoted`; supersede wins ->
        # it voided the promote item, so promote finds it already resolved.
        assert isinstance(errors[0], (InvalidTransition, ItemAlreadyResolved)), (
            f"expected InvalidTransition or ItemAlreadyResolved, got {errors[0]!r}"
        )

        hist = await store.history(d.decision_id)
        assert hist.decision.status in ("promoted", "superseded")
        assert _fold(hist.transitions) == hist.decision.status

    async def test_record_declared_supersedes_lock_order_does_not_deadlock(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """Regression: `record()` used to lock each declared `supersedes`
        target one at a time, in declaration order -- two concurrent
        `record()` calls naming the same two targets in opposite order could
        each hold one row lock while waiting on the other's, a real Postgres
        deadlock (escaping as an untyped `psycopg.errors.DeadlockDetected`
        instead of a typed engine error, I-1). Batching the subject + every
        declared target into one sorted `lock_decisions` call removes the
        cross-call ordering disagreement: the two calls now still serialize
        (I-1), but one simply waits for the other's row lock rather than
        each waiting on a lock the other holds."""
        p = await engine.record(_nd(scenario="target P"), RECORDER)
        q = await engine.record(_nd(scenario="target Q"), RECORDER)

        async def supersede_both(order: list[UUID], scenario: str) -> Decision:
            return await engine.record(_nd(scenario=scenario, supersedes=order), RECORDER)

        results = await asyncio.wait_for(
            asyncio.gather(
                supersede_both([p.decision_id, q.decision_id], "supersedes P then Q"),
                supersede_both([q.decision_id, p.decision_id], "supersedes Q then P"),
                return_exceptions=True,
            ),
            timeout=10,
        )

        outcomes = [r for r in results if not isinstance(r, BaseException)]
        errors = [r for r in results if isinstance(r, BaseException)]
        assert len(outcomes) == 1, f"expected exactly one full success, got {results!r}"
        assert len(errors) == 1, f"expected exactly one failure, got {results!r}"
        assert isinstance(errors[0], InvalidTransition), (
            f"expected InvalidTransition (the loser sees its target already "
            f"superseded by the winner), got {errors[0]!r}"
        )

    async def test_recommend_on_archived_reactivates(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "short_term", "not_promoted")
        await engine.archive([d.decision_id], ENGINE_ACTOR)
        assert await _status(store, d.decision_id) == "archived"

        item_id = await engine.recommend(d.decision_id, RECORDER, "worth another look")
        assert item_id is not None
        assert await _status(store, d.decision_id) == "not_promoted"

        hist = await store.history(d.decision_id)
        # The last two transitions are this recommend() call's own pair — the
        # implicit reactivation followed immediately by the recommendation,
        # both in the one transaction (FR-3.4).
        assert [t.action for t in hist.transitions[-2:]] == ["reactivated", "recommended"]
        reactivated = hist.transitions[-2]
        assert reactivated.new_status == "not_promoted"


# ===========================================================================
# Declared partial replacement (FR-1.4 / FR-3.1a): executes in the recording's
# own transaction, under exactly `partially_supersede`'s rules
# ===========================================================================


def _partial(target: UUID, part: str = "the retry ruling") -> DeclaredPartialReplacement:
    return DeclaredPartialReplacement(target=target, part=part)


class TestDeclaredPartialReplacement:
    async def test_record_long_term_links_and_reads_like_the_act(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        new = await engine.record_long_term(
            _nd(scenario="replaces one ruling", partially_supersedes=[_partial(old.decision_id)]),
            HUMAN,
        )
        assert await _status(store, old.decision_id) == "current"
        hist = await store.history(old.decision_id)
        assert [(p.decision.decision_id, p.part) for p in hist.partial_replacers] == [
            (new.decision_id, "the retry ruling")
        ]
        assert hist.successors == []
        page = await store.relevant(domains=["eng"], limit=100)
        assert {item.id: item.partially_replaced for item in page.items}[old.decision_id] is True
        actions = [t.action for t in hist.transitions]
        assert actions.count("partial_replacement_linked") == 1
        new_hist = await store.history(new.decision_id)
        assert [t.action for t in new_hist.transitions].count("partial_replacement_linked") == 1

    async def test_record_short_term_by_agent_on_short_term_target(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await engine.record(_nd(scenario="old"), RECORDER)
        new = await engine.record(
            _nd(scenario="new", partially_supersedes=[_partial(old.decision_id)]), RECORDER
        )
        assert await _status(store, old.decision_id) == "current"
        hist = await store.history(old.decision_id)
        assert [p.decision.decision_id for p in hist.partial_replacers] == [new.decision_id]

    async def test_record_by_agent_on_long_term_target_is_refused_and_rolls_back(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        new_id = uuid4()
        with pytest.raises(AuthorityViolation):
            await engine.record(
                _nd(decision_id=new_id, partially_supersedes=[_partial(old.decision_id)]),
                RECORDER,
            )
        assert await store.get_decision(new_id) is None
        assert (await store.history(old.decision_id)).partial_replacers == []
        assert (await store.open_queue()).items == []

    async def test_record_by_human_on_long_term_target(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        new = await engine.record(
            _nd(scenario="short-term note", partially_supersedes=[_partial(old.decision_id)]),
            HUMAN,
        )
        hist = await store.history(old.decision_id)
        assert [p.decision.decision_id for p in hist.partial_replacers] == [new.decision_id]

    async def test_missing_target_is_refused_and_rolls_back(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        for record in (engine.record, engine.record_long_term):
            new_id = uuid4()
            with pytest.raises(DecisionNotFound):
                await record(
                    _nd(decision_id=new_id, partially_supersedes=[_partial(uuid4())]), HUMAN
                )
            assert await store.get_decision(new_id) is None

    async def test_superseded_target_is_accepted(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        dead = await reach(engine, store, "long_term", "superseded")
        new = await engine.record_long_term(
            _nd(scenario="late partial", partially_supersedes=[_partial(dead.decision_id)]),
            HUMAN,
        )
        assert await _status(store, dead.decision_id) == "superseded"
        hist = await store.history(dead.decision_id)
        assert [p.decision.decision_id for p in hist.partial_replacers] == [new.decision_id]

    async def test_self_replacement_is_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        new_id = uuid4()
        with pytest.raises(InvalidTransition):
            await engine.record(
                _nd(decision_id=new_id, partially_supersedes=[_partial(new_id)]), RECORDER
            )
        assert await store.get_decision(new_id) is None

    async def test_promote_refined_links_declared_partial(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        source = await engine.record(_nd(scenario="short-term source"), RECORDER)
        old = await engine.record_long_term(_nd(scenario="old durable policy"), HUMAN)
        refined = await engine.promote_refined(
            [source.decision_id],
            _nd(scenario="refined", partially_supersedes=[_partial(old.decision_id)]),
            HUMAN,
        )
        assert await _status(store, source.decision_id) == "promoted"
        hist = await store.history(old.decision_id)
        assert [p.decision.decision_id for p in hist.partial_replacers] == [refined.decision_id]

    async def test_promote_refined_refused_partial_rolls_back_all(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        source = await engine.record(_nd(scenario="short-term source"), RECORDER)
        refined_id = uuid4()
        with pytest.raises(DecisionNotFound):
            await engine.promote_refined(
                [source.decision_id],
                _nd(decision_id=refined_id, partially_supersedes=[_partial(uuid4())]),
                HUMAN,
            )
        assert await _status(store, source.decision_id) == "current"
        assert await store.get_decision(refined_id) is None


# ===========================================================================
# The lock rule: one sorted `lock_decisions` call per transaction takes every
# decision row the act needs, before its first write that references them
# ===========================================================================


class _SpyStore(PostgresStore):
    """Records, per transaction, the ids of every `lock_decisions` call; an
    optional hook runs before the n-th call (0-based), to put an event exactly
    between two attempts of an act."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.lock_calls: list[tuple[Tx, list[UUID]]] = []
        self.before_lock_call: dict[int, Callable[[], Awaitable[None]]] = {}

    async def lock_decisions(self, tx: Tx, ids: Any) -> Any:
        hook = self.before_lock_call.pop(len(self.lock_calls), None)
        if hook is not None:
            await hook()
        self.lock_calls.append((tx, list(ids)))
        return await super().lock_decisions(tx, ids)

    def attempts_since(self, mark: int) -> int:
        """How many transactions took locks since `mark = len(lock_calls)` (a
        restart is a new transaction)."""
        return len({id(tx) for tx, _ in self.lock_calls[mark:]})

    def assert_final_attempt_locks_once(self, *new_ids: UUID) -> None:
        """The lock rule: in the final attempt every later call takes only rows
        the first call already held (plus the act's own new rows)."""
        last_tx = self.lock_calls[-1][0]
        calls = [ids for tx, ids in self.lock_calls if tx is last_tx]
        allowed = set(calls[0]) | set(new_ids)
        assert all(set(ids) <= allowed for ids in calls[1:]), calls

    def first_lock_of_last_tx(self) -> list[UUID]:
        last_tx = self.lock_calls[-1][0]
        return next(ids for tx, ids in self.lock_calls if tx is last_tx)


@pytest.fixture()
async def spy(pg_dsn: str, scratch_schema: str, store: PostgresStore) -> AsyncIterator[_SpyStore]:
    s = _SpyStore(dsn=pg_dsn, schema_name=scratch_schema, embedding_dim=768)
    yield s
    await s.aclose()


class TestClaimTargetsAreLockedInOneCall:
    async def test_promote_refined_locks_source_and_claim_targets_in_one_call(
        self, spy: _SpyStore, store: PostgresStore
    ) -> None:
        engine = LifecycleEngine(spy)
        target = await engine.record_long_term(_nd(scenario="claim target"), HUMAN)
        source = await engine.record(
            _nd(scenario="source", supersedes=[target.decision_id]), RECORDER
        )
        mark = len(spy.lock_calls)
        refined = await engine.promote_refined([source.decision_id], _nd(scenario="refined"), HUMAN)
        assert {source.decision_id, target.decision_id} <= set(spy.first_lock_of_last_tx())
        spy.assert_final_attempt_locks_once(refined.decision_id)
        assert (
            spy.attempts_since(mark) == 2
        )  # first attempt found the claim under the lock: restart
        assert await _status(store, target.decision_id) == "superseded"
        links = (await store.history(target.decision_id)).links
        assert [link.from_id for link in links if link.kind == "SUPERSEDES"] == [
            refined.decision_id
        ]

    async def test_promote_locks_source_and_known_claim_targets_in_one_call(
        self, spy: _SpyStore, store: PostgresStore
    ) -> None:
        engine = LifecycleEngine(spy)
        target = await engine.record_long_term(_nd(scenario="claim target"), HUMAN)
        source = await engine.record(
            _nd(scenario="source", supersedes=[target.decision_id]), RECORDER
        )
        item_id = await engine.recommend(source.decision_id, RECORDER, "promote me")
        assert item_id is not None
        mark = len(spy.lock_calls)
        lt_copy = await engine.promote(item_id, HUMAN)
        assert {source.decision_id, target.decision_id} <= set(spy.first_lock_of_last_tx())
        spy.assert_final_attempt_locks_once(lt_copy.decision_id)
        assert spy.attempts_since(mark) == 2

    async def test_promote_with_a_claim_arriving_between_two_attempts_restarts_again(
        self, spy: _SpyStore, store: PostgresStore
    ) -> None:
        engine = LifecycleEngine(spy)
        first = await engine.record_long_term(_nd(scenario="first claim target"), HUMAN)
        second = await engine.record_long_term(_nd(scenario="second claim target"), HUMAN)
        source = await engine.record(
            _nd(scenario="source", supersedes=[first.decision_id]), RECORDER
        )
        item_id = await engine.recommend(source.decision_id, RECORDER, "promote me")
        assert item_id is not None

        async def second_claim_arrives() -> None:
            async def file() -> None:
                async with store.transaction() as tx:
                    await store.enqueue(
                        tx,
                        "supersede",
                        source.decision_id,
                        second.decision_id,
                        RECORDER,
                        None,
                        None,
                    )

            # No lock is held yet between attempts; a filing that blocks would
            # mean one is: fail instead of hanging.
            await asyncio.wait_for(file(), timeout=5)

        # lock call 0 = attempt 1; call 1 = attempt 2, right after the rollback
        mark = len(spy.lock_calls)
        spy.before_lock_call[mark + 1] = second_claim_arrives
        lt_copy = await engine.promote(item_id, HUMAN)

        assert spy.attempts_since(mark) == 3
        assert {source.decision_id, first.decision_id, second.decision_id} <= set(
            spy.first_lock_of_last_tx()
        )
        spy.assert_final_attempt_locks_once(lt_copy.decision_id)
        assert await _status(store, first.decision_id) == "superseded"
        assert await _status(store, second.decision_id) == "superseded"

    async def test_promote_peek_does_not_miss_an_item_behind_fifty_older_ones(
        self, spy: _SpyStore, store: PostgresStore
    ) -> None:
        engine = LifecycleEngine(spy)
        for n in range(55):
            filler = await engine.record(_nd(scenario=f"older candidate {n}"), RECORDER)
            await engine.recommend(filler.decision_id, RECORDER, "older")
        target = await engine.record_long_term(_nd(scenario="claim target"), HUMAN)
        source = await engine.record(
            _nd(scenario="source", supersedes=[target.decision_id]), RECORDER
        )
        item_id = await engine.recommend(source.decision_id, RECORDER, "promote me")
        assert item_id is not None
        lt_copy = await engine.promote(item_id, HUMAN)
        assert {source.decision_id, target.decision_id} <= set(spy.first_lock_of_last_tx())
        spy.assert_final_attempt_locks_once(lt_copy.decision_id)

    async def test_record_locks_declared_partial_target_with_the_others(
        self, spy: _SpyStore
    ) -> None:
        engine = LifecycleEngine(spy)
        a = await engine.record(_nd(scenario="a"), RECORDER)
        b = await engine.record(_nd(scenario="b"), RECORDER)
        c = await engine.record(_nd(scenario="c"), RECORDER)
        new = await engine.record(
            _nd(
                scenario="new",
                supersedes=[a.decision_id],
                supplements=[b.decision_id],
                partially_supersedes=[_partial(c.decision_id)],
            ),
            RECORDER,
        )
        assert set(spy.first_lock_of_last_tx()) == {
            new.decision_id,
            a.decision_id,
            b.decision_id,
            c.decision_id,
        }


class TestResolveConflictRefinedDeclaredRelations:
    """`resolve_conflict(refined=...)` records a new decision, so the relations
    declared on `refined` execute in that same transaction (FR-1.4), through the
    same helper as `record_long_term`/`promote_refined`."""

    async def _conflict(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> tuple[Decision, Decision, int]:
        a = await reach(engine, store, "long_term", "current")
        b = await reach(engine, store, "long_term", "current")
        return a, b, await _enqueue_conflict(store, a.decision_id, b.decision_id)

    async def _refined_id(self, store: PostgresStore, side: Decision) -> UUID:
        links = (await store.history(side.decision_id)).links
        return next(link.from_id for link in links if link.kind == "SUPERSEDES")

    async def test_declared_supersedes_executes(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a, _b, item_id = await self._conflict(engine, store)
        other = await engine.record_long_term(_nd(scenario="unrelated durable policy"), HUMAN)
        await engine.resolve_conflict(
            item_id, HUMAN, refined=_nd(scenario="merged", supersedes=[other.decision_id])
        )
        refined_id = await self._refined_id(store, a)
        assert await _status(store, other.decision_id) == "superseded"
        links = (await store.history(other.decision_id)).links
        assert [(link.from_id, link.kind) for link in links] == [(refined_id, "SUPERSEDES")]

    async def test_declared_supplements_executes(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a, _b, item_id = await self._conflict(engine, store)
        other = await engine.record_long_term(_nd(scenario="unrelated durable policy"), HUMAN)
        await engine.resolve_conflict(
            item_id, HUMAN, refined=_nd(scenario="merged", supplements=[other.decision_id])
        )
        refined_id = await self._refined_id(store, a)
        assert await _status(store, other.decision_id) == "current"
        links = (await store.history(other.decision_id)).links
        assert [(link.from_id, link.kind) for link in links] == [(refined_id, "SUPPLEMENTS")]

    async def test_declared_partial_replacement_executes(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a, _b, item_id = await self._conflict(engine, store)
        other = await engine.record_long_term(_nd(scenario="unrelated durable policy"), HUMAN)
        await engine.resolve_conflict(
            item_id,
            HUMAN,
            refined=_nd(scenario="merged", partially_supersedes=[_partial(other.decision_id)]),
        )
        refined_id = await self._refined_id(store, a)
        hist = await store.history(other.decision_id)
        assert [(p.decision.decision_id, p.part) for p in hist.partial_replacers] == [
            (refined_id, "the retry ruling")
        ]

    async def test_refused_relation_rolls_back_the_whole_resolution(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        from uuid import uuid4

        a, b, item_id = await self._conflict(engine, store)
        dead = await reach(engine, store, "long_term", "superseded")
        refined_id = uuid4()
        with pytest.raises(InvalidTransition):
            await engine.resolve_conflict(
                item_id,
                HUMAN,
                refined=_nd(decision_id=refined_id, supersedes=[dead.decision_id]),
            )
        assert await store.get_decision(refined_id) is None
        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"
        assert [v.item.item_id for v in (await store.open_queue(kinds=["conflict"])).items] == [
            item_id
        ]

    async def test_partial_replacement_of_a_side_is_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """The resolution replaces both sides whole, so "replaces part of side
        a" cannot also be true (FR-3.1b); the whole resolution rolls back."""
        from uuid import uuid4

        a, b, item_id = await self._conflict(engine, store)
        refined_id = uuid4()
        with pytest.raises(InvalidTransition):
            await engine.resolve_conflict(
                item_id,
                HUMAN,
                refined=_nd(decision_id=refined_id, partially_supersedes=[_partial(a.decision_id)]),
            )
        assert await store.get_decision(refined_id) is None
        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, b.decision_id) == "current"

    async def test_short_term_refined_declaring_a_long_term_supersede_is_refused(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        """FR-5.2a tier symmetry holds here: unlike `record`, nothing is queued as
        a claim; the whole resolution is refused."""
        a = await reach(engine, store, "short_term", "current")
        b = await reach(engine, store, "short_term", "current")
        item_id = await _enqueue_conflict(store, a.decision_id, b.decision_id)
        lt = await engine.record_long_term(_nd(scenario="durable policy"), HUMAN)
        with pytest.raises(InvalidTransition):
            await engine.resolve_conflict(
                item_id, HUMAN, refined=_nd(scenario="merged", supersedes=[lt.decision_id])
            )
        assert await _status(store, a.decision_id) == "current"
        assert await _status(store, lt.decision_id) == "current"

    async def test_declared_supersedes_of_a_side_does_not_supersede_twice(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        a, _b, item_id = await self._conflict(engine, store)
        await engine.resolve_conflict(
            item_id, HUMAN, refined=_nd(scenario="merged", supersedes=[a.decision_id])
        )
        hist = await store.history(a.decision_id)
        assert [t.action for t in hist.transitions].count("superseded") == 1
        assert len([link for link in hist.links if link.kind == "SUPERSEDES"]) == 1

    async def test_declared_targets_are_in_the_one_sorted_lock_call(
        self, spy: _SpyStore, store: PostgresStore
    ) -> None:
        engine = LifecycleEngine(spy)
        a, b, item_id = await self._conflict(engine, store)
        x = await engine.record_long_term(_nd(scenario="x"), HUMAN)
        y = await engine.record_long_term(_nd(scenario="y"), HUMAN)
        z = await engine.record_long_term(_nd(scenario="z"), HUMAN)
        await engine.resolve_conflict(
            item_id,
            HUMAN,
            refined=_nd(
                scenario="merged",
                supersedes=[x.decision_id],
                supplements=[y.decision_id],
                partially_supersedes=[_partial(z.decision_id)],
            ),
        )
        assert {a.decision_id, b.decision_id, x.decision_id, y.decision_id, z.decision_id} <= set(
            spy.first_lock_of_last_tx()
        )


# ===========================================================================
# retire — a human takes a long-term decision out of force, no replacement
# ===========================================================================


async def _transition_count(store: PostgresStore, decision_id: UUID) -> int:
    return len((await store.history(decision_id)).transitions)


class TestRetire:
    async def test_a_human_retires_a_long_term_decision(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "long_term", "current")
        before = await store.history(d.decision_id)
        await engine.retire(d.decision_id, HUMAN, "no longer applies")
        after = await store.history(d.decision_id)
        assert await _status(store, d.decision_id) == "retired"
        assert len(after.transitions) == len(before.transitions) + 1
        last = after.transitions[-1]
        assert (last.action, last.actor, last.reason, last.new_status) == (
            "retired",
            HUMAN,
            "no longer applies",
            "retired",
        )
        assert await _snapshot(store, d.decision_id) == _content_snapshot(before.decision)
        assert after.links == before.links
        assert _fold(after.transitions) == "retired"

    async def test_retire_refuses(self, engine: LifecycleEngine, store: PostgresStore) -> None:
        from uuid import uuid4

        lt = await reach(engine, store, "long_term", "current")
        st = await reach(engine, store, "short_term", "current")
        old = await reach(engine, store, "long_term", "superseded")
        gone = await reach(engine, store, "long_term", "retired")
        cases: list[tuple[UUID, Actor, str, type[BaseException]]] = [
            (lt.decision_id, RECORDER, "why", AuthorityViolation),
            (lt.decision_id, ENGINE_ACTOR, "why", AuthorityViolation),
            (lt.decision_id, HUMAN, "  ", ValueError),
            (st.decision_id, HUMAN, "why", InvalidTransition),
            (old.decision_id, HUMAN, "why", InvalidTransition),
            (gone.decision_id, HUMAN, "again", InvalidTransition),
        ]
        for decision_id, actor, reason, error in cases:
            count = await _transition_count(store, decision_id)
            with pytest.raises(error):
                await engine.retire(decision_id, actor, reason)
            assert await _transition_count(store, decision_id) == count
        with pytest.raises(DecisionNotFound):
            await engine.retire(uuid4(), HUMAN, "why")
        assert await _status(store, lt.decision_id) == "current"

    async def test_retire_voids_open_queue_items(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        lt = await reach(engine, store, "long_term", "current")
        other = await engine.record(_nd(scenario="other"), RECORDER)
        async with store.transaction() as tx:
            item_id = await store.enqueue(
                tx, "link", lt.decision_id, other.decision_id, RECORDER, "maybe related", 0.5
            )
        assert item_id is not None
        await engine.retire(lt.decision_id, HUMAN, "no longer applies")
        with pytest.raises(ItemAlreadyResolved):
            await engine.apply_item(item_id, HUMAN)
        voided = {
            t.payload["item_id"]
            for t in (await store.history(lt.decision_id)).transitions
            if t.action == "voided" and t.payload is not None
        }
        assert item_id in voided

    async def test_a_retired_decision_is_out_of_the_default_reads(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        d = await reach(engine, store, "long_term", "retired")
        assert d.decision_id not in {i.id for i in (await store.relevant(domains=["eng"])).items}
        page = await store.relevant(domains=["eng"], status=("retired",))
        assert [i.id for i in page.items] == [d.decision_id]
        got = await store.get_many([d.decision_id])
        assert [x.status for x in got] == ["retired"]

    async def test_a_retired_decision_is_no_supersede_target(
        self, engine: LifecycleEngine, store: PostgresStore
    ) -> None:
        old = await reach(engine, store, "long_term", "retired")
        new = await engine.record_long_term(_nd(scenario="successor"), HUMAN)
        with pytest.raises(InvalidTransition):
            await engine.supersede(new.decision_id, old.decision_id, HUMAN)
        with pytest.raises(InvalidTransition):
            await engine.record_long_term(
                _nd(scenario="declares", supersedes=[old.decision_id]), HUMAN
            )
        assert (await store.history(old.decision_id)).successors == []
        assert await _status(store, old.decision_id) == "retired"

    @pytest.mark.parametrize("status", ["superseded", "retired"])
    async def test_a_retired_decision_takes_status_neutral_links_like_a_superseded_one(
        self, engine: LifecycleEngine, store: PostgresStore, status: str
    ) -> None:
        old = await reach(engine, store, "long_term", status)
        new = await engine.record_long_term(_nd(scenario="later detail"), HUMAN)
        await engine.supplement(new.decision_id, old.decision_id, HUMAN)
        await engine.partially_supersede(new.decision_id, old.decision_id, "one ruling", HUMAN)
        assert await _status(store, old.decision_id) == status
        declared = await engine.record_long_term(
            _nd(
                scenario="declares",
                supplements=[old.decision_id],
                partially_supersedes=[_partial(old.decision_id)],
            ),
            HUMAN,
        )
        assert await _status(store, old.decision_id) == status
        hist = await store.history(old.decision_id)
        both = {new.decision_id, declared.decision_id}
        assert {d.decision_id for d in hist.supplements} == both
        assert {p.decision.decision_id for p in hist.partial_replacers} == both
