# Retire a Long-Term Decision Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A person can take a long-term decision out of force without a replacement: the act `retire`, with a reason.

**Architecture:** One new act in `LifecycleEngine`, in the form of `discard`: one transaction that locks the decision, checks it, writes one transition and voids its open queue items. A long-term decision gets a third status, `retired`. The status column is free text, so no migration is necessary. The default reads (`status=("current",)`) leave a retired decision out with no change.

**Tech Stack:** Python 3.13, PostgreSQL, binnacle-core 0.7.0 → 0.8.0, binnacle-router (FastAPI).

**Spec:** Owner decision 2026-12-22 (Meridian spec `2026-12-20-systems-modules-decisions-design.md`, piece 3, "A decision with no proposal has Choose and Discard"): Binnacle 0.7.0 can not take a long-term decision out of force (`discard` and `archive` refuse it), so Binnacle gets the act. Requirement text: Task 3 writes it into `docs/binnacle-core/REQUIREMENTS.md` as FR-3.6.

## Global Constraints

- **One transaction** for the whole act (the owner's rule for each change of a recorded decision).
- A decision never changes: `retire` changes the status only, as `superseded` does. Every field and every link stays.
- Only a human retires (`actor.kind == "human"`). A reason is required: not None and not blank.
- Only a long-term decision with status `current` can be retired.
- `retired` is final: no act brings the decision back. (To have it again, a person records it again.)
- No migration. No new dependency.
- TDD: the failing test first, through the real database (`packages/binnacle-core/tests/db`); show the red run.
- Run no command that deletes. Read nothing under `~/.config`. Never print the DSN.
- `scripts/check.sh` stays green.

## Review Focus

1. A retired decision must not come back in `relevant` with the default status, and must come back when the caller asks for `status=("retired",)`.
2. A new decision that names a retired decision in `supersedes`, `partially_supersedes` or `supplements` (declared relations and the direct acts): it must be refused as for a `superseded` target, with no partial write.
3. A retired decision that has an open queue item (for example a `conflict` item): the item is voided in the same transaction.
4. A second `retire` of the same decision, and a `retire` of a `superseded` decision: `InvalidTransition`, no second transition row.
5. An agent or the engine calls `retire`: `AuthorityViolation`, no write.

---

### Task 1: The act `retire` in binnacle-core

**Files:**
- Modify: `packages/binnacle-core/src/binnacle_core/domain/models.py` (`LongStatus`, `TransitionAction`)
- Modify: `packages/binnacle-core/src/binnacle_core/application/lifecycle.py` (`LifecycleEngine.retire`)
- Modify: `packages/binnacle-core/src/binnacle_core/client.py` (`Binnacle.retire`)
- Modify: `packages/binnacle-core/src/binnacle_core/application/query.py` (`_DEAD_STATUSES`) and each other place that lists the statuses out of force (search `"superseded"` in `src`)
- Test: `packages/binnacle-core/tests/db/test_lifecycle.py` (or a new `test_retire.py` beside it), `tests/db/test_query.py`

**Interfaces:**
- Produces:

```python
LongStatus = Literal["current", "superseded", "retired"]
# TransitionAction gains "retired"


class LifecycleEngine:
    async def retire(self, decision_id: UUID, actor: Actor, reason: str) -> None:
        """Take a long-term decision out of force with no replacement (FR-3.6). Human only.
        Voids the decision's open queue items.

        Raises:
            DecisionNotFound, AuthorityViolation (not a human),
            ValueError("retire requires a reason") for a blank reason,
            InvalidTransition (short-term, or a long-term decision that is not `current`).
        """


class Binnacle:
    async def retire(self, decision_id: UUID, actor: Actor, reason: str) -> None: ...
```

- [ ] **Step 1: Failing tests** (real database):
  - `test_a_human_retires_a_long_term_decision`: status `retired`; one transition `("retired", actor, reason, new_status="retired")`; `history` shows it; every field and link is as before.
  - `test_retire_refuses`: an agent → `AuthorityViolation`; a blank reason → `ValueError`; a short-term decision → `InvalidTransition`; a `superseded` decision → `InvalidTransition`; a second retire → `InvalidTransition`; an unknown id → `DecisionNotFound`. After each refusal the transition count is unchanged.
  - `test_retire_voids_open_queue_items` (Review Focus 3).
  - `test_a_retired_decision_is_out_of_the_default_reads`: `relevant()` leaves it out; `relevant(status=("retired",))` gives it; `get_many` gives it with status `retired`.
  - `test_a_retired_decision_is_no_relation_target`: `record_long_term` with `supersedes=[retired]`, the same for `partially_supersedes` and `supplements`, and the direct acts `supersede` / `partially_supersede` / `supplement`: each refused as for a `superseded` target, and nothing is written.
- [ ] **Step 2: Run, see each fail.**
- [ ] **Step 3: Implement** `retire` in the form of `discard` (peek, authority check, one transaction: `_lock_one`, status checks, `apply_transition(tx, id, "retired", actor.as_str(), reason, None, "retired")`, `_void_open_items`). Add `retired` where the code lists the statuses out of force. Correct the relation validation only if a red test shows that a retired target is accepted.
- [ ] **Step 4: Run the core suite; mypy, ruff, lint-imports. Commit.**

### Task 2: The route in binnacle-router

**Files:**
- Modify: `packages/binnacle-router/src/binnacle_router/routes/decisions.py` (beside the discard route, same form and same error mapping)
- Test: `packages/binnacle-router/tests/test_decisions_write.py`

**Interfaces:**
- Consumes: `Binnacle.retire`.
- Produces: `POST /decisions/{decision_id}/retire` with body `{"reason": "<text>"}`; the status codes of the discard route for the same error kinds; a blank reason → 422.

- [ ] **Step 1: Failing tests:** success; not a human → the code that discard gives for `AuthorityViolation`; a decision that is not `current` long-term → the code for `InvalidTransition`; unknown id → 404; blank reason → 422. If the router has a generated OpenAPI file or a client, regenerate it as the repo does.
- [ ] **Step 2: Run, fail. Step 3: Implement. Step 4: Router suite. Commit.**

### Task 3: Requirements, ADR, version

- [ ] `docs/binnacle-core/REQUIREMENTS.md`: **FR-3.6 Retire.** A human can retire a long-term decision that is `current`, with a reason. The decision gets the status `retired`: it is out of force, it has no replacement, it stays readable with its links, and no act brings it back. Its open queue items are voided. A retired decision is no target of a relation. Update each list of the long-term statuses in the documents (`docs/binnacle-core/ARCHITECTURE.md`, `docs/OVERVIEW.md`, the router's requirements if they list the routes).
- [ ] `docs/adr/0003-retire-a-long-term-decision.md` in the form of ADR 0002: context (a long-term decision could leave `current` only through a replacement; the one-time pass in Meridian finds decisions that are about nothing that exists), decision, consequences (a third long-term status; final; the default reads are unchanged).
- [ ] Version 0.8.0 in each place where 0.7.0 is (as the commit `9d8b07f` did for 0.7.0), the changelog entry, `uv lock` if the repo keeps it in step. `scripts/check.sh` green. Commit.

## Not in this plan

- An act that brings a retired decision back. Record the decision again.
- binnacle-ui: a Retire button. Meridian's "Not pinned" view is the first caller (MERIDIAN-234).
- What happens to the part of X when a decision that partially replaced X is retired: the link stays as history; no status of X changes. Record as an issue if a real case comes.
