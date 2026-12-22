# Changelog

All notable changes to `binnacle-core` are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/) and
[SemVer](https://semver.org/).

## [0.8.0] - 2026-12-22

### Added

- `Binnacle.retire(decision_id, actor, reason)` (FR-3.6, ADR 0003): a human takes a
  `current` long-term decision out of force with no replacement. New long-term
  status `retired` and transition action `retired`; final, no act brings it back.
  The act voids the decision's open queue items in the same transaction. Not a
  human: `AuthorityViolation`; blank reason: `ValueError`; short-term or not
  `current`: `InvalidTransition`. `supersede` and a declared `supersedes=` refuse a
  retired target; `supplement`, `partially_supersede` and their declared forms
  accept it (FR-3.1b). `precedent(include_dead=False)` drops a retired decision.
  Router: `POST /decisions/{id}:retire` with body `{"reason": "..."}`.

## [0.7.0] - 2026-12-21

### Added

- `NewDecision.partially_supersedes: list[DeclaredPartialReplacement]` (new public
  type `DeclaredPartialReplacement(target, part)`): a recording declares a partial
  replacement (FR-1.4, FR-3.1a) of an earlier decision, executed in the
  recording's own transaction by `record`, `record_long_term` and
  `promote_refined`, under exactly `partially_supersede`'s rules. A long-term
  target needs a human actor (an agent is refused with `AuthorityViolation`; the
  queue cannot carry `part`, so nothing is queued); a missing target
  (`DecisionNotFound`) or a claim FR-3.1b refuses (`InvalidTransition`) rolls the
  whole recording back. The field enters `content_hash()` only when not empty, so
  every existing decision keeps its hash (FR-1.6). `NewDecision` refuses a target
  twice in `partially_supersedes`, and a target in both `supersedes` and
  `partially_supersedes` (`ValueError`).

### Fixed

- `resolve_conflict(refined=...)` now executes the relations declared on `refined`
  (FR-1.4) in the same transaction, after superseding the two sides; the declared
  targets are locked with the sides in one sorted call. A refused relationship
  refuses the whole resolution.
- The peek that lets item-first acts (`promote`, `decline`, `apply_item`,
  `dismiss_item`, `resolve_conflict`) lock their decisions before touching the
  queue now reads the item by id (`StorePort.get_open_item`) instead of scanning
  the first 50 open items, so it no longer misses an item behind 50 older ones.
- Deadlock paths: `promote` and `promote_refined` now lock the source, its pending
  supersede claim targets and the declared targets in ONE sorted call (a claim
  found under the lock outside the set restarts the transaction with the larger
  set); the discovery sweep and the embedding
  backfill lock every decision they write against in one sorted call before
  their first write.
- `record_long_term` (FR-4.4) and `promote_refined` (FR-4.6) now execute the
  `supersedes=` / `supplements=` declared on the new long-term decision (FR-1.4)
  in the same transaction, under the rules of `supersede` / `supplement`
  (FR-5.2a / FR-5.3). Before, the declaration was stored on the row and nothing
  executed it: no link, and the target kept its status. A refused relationship
  (`DecisionNotFound`, `InvalidTransition`) refuses the whole act.

## [0.6.0] - 2026-11-08

### Added

- **Partial replacement between decisions** (FR-3.1a/3.1b/3.1c,
  [ADR 0002](../../docs/adr/0002-whole-and-partial-replacement.md)):
  `Binnacle.partially_supersede(new_id, old_id, part, actor)` records that a
  later decision replaced only SOME of an earlier decision's rulings. It links
  the two with the new `PARTIALLY_SUPERSEDES` kind (carrying `part`, prose
  naming what was replaced) and appends `partial_replacement_linked`
  transitions, changing no status: the target remains the authority for every
  ruling the replacer left in force, so it stays `current` and stays in
  current-status reads. Previously the only way to record such a relationship
  was `supersede`, which asserts that the whole decision has fallen.
- `links.part` and the `links_part_iff_partial` CHECK constraint (migration
  `0005_link_part`), so a partial-replacement link with no part is refused by
  the database, not only by the Lifecycle Engine.
- `HistoryRecord.partial_replacers` — each partial replacer paired with the
  part it replaced (new public type `PartialReplacement`). `Link` gains `part`
  (`None` for every other kind), so `history()` and `export()` carry it.
  Supersession chains (`predecessors`/`successors`) stay whole-replacement
  only, so a caller can still ask "is anything here in force?" truthfully.
- `StorePort.links_between(tx, a, b)`, a tx-scoped read of the links between
  two decisions, for the refusal checks below.
- `CompactDecision.partially_replaced` (FR-3.1c): every compact read
  (`relevant()`, `precedent()`, `changes()`, `by_source()`,
  `aging_unrecommended()`) now reports whether a later decision replaced part
  of the listed one, computed in SQL alongside `outcome_truncated`. The flag,
  not the `part` text, which belongs to `history()`. Supplements are absent
  from these reads and this is not, because the relations are asymmetric: a
  supplement adds, so missing it costs a consumer context, while a partial
  replacement subtracts, so missing it means relying on a ruling that is gone
  behind a `current` status that is true and still misleading.

### Changed

- `supersede` (and `apply_item`/`resolve_conflict`'s winner path) now raise
  `InvalidTransition` when the pair already carries a partial-replacement link
  — the whole-and-partial refusal applies in either order of recording.
- `StorePort.insert_link` takes an optional keyword-only `part`. Existing call
  sites are unaffected.
- `partially_supersede` raises `ValueError` for a blank or whitespace-only
  `part` (FR-3.1a). This is input validation, not one of FR-3.1b's three
  refusals: those reject statements that cannot be true, while a part naming
  nothing leaves the link unreadable. The `part` is stored stripped of leading
  and trailing whitespace (never interior) so that the value persisted is the
  value the refusal ran against.
- The whole-and-partial refusal applies in **either orientation**, not only in
  either order of recording (FR-3.1b): A wholly replacing B and B replacing
  part of A order the pair in opposite directions, so both cannot hold.
- `HistoryRecord` and `CompactDecision` each gained a required field
  (`partial_replacers`, `partially_replaced`). Keyword construction is
  unaffected; positional construction of these two read models breaks.

## [0.5.0] - 2026-09-05

### Added

- `Tier`, `PrecedentHit`, `BackfillSummary`, `DiscoverySummary`, and
  `ArchivalSummary` are re-exported from the top-level package. They are
  named by public method signatures, so callers restricted to the public
  surface previously could not annotate what those methods return.
- A `py.typed` marker, so consumers' type checkers treat this package's
  types as real rather than `Any`.

## [0.4.0] - 2026-09-05

### Added

- Sortable ordering on `relevant()` (`decided_at`, `recorded_at`,
  `last_touched_at`, `valid_until`), plus `evidence` and `expiring_before`
  filters.
- Keyset pagination on `relevant()` and `queue()` via opaque cursors.
- `relevant_count()`, `queue_summary()`, `domain_summary()`.
- `after_id` tiebreaker on `changes()`.
- New public types `Page` and `DomainSummary`, and new typed errors
  `InvalidCursor` (a malformed cursor, or one replayed under a different
  ordering) and `InvalidSort` (an unrecognized sort key) — both raised
  rather than allowed to escape as a bare `ValueError`/`KeyError`.
- Migration `0004_evidence_ref_index`, a partial index backing the
  `evidence` filter. Hosts must run `migrate()` to pick it up; a rollback
  step ships with it.

### Changed

- **Breaking:** `relevant()` and `queue()` return `Page[...]` rather than bare
  lists. An input-only cursor cannot support the derived `last_touched_at`
  sort key, since callers cannot see a derived value in returned rows.
  `queue()` also gains a default `limit=50` where it previously returned
  every open item unbounded — a mechanical `.queue()` → `.queue().items`
  migration type-checks cleanly but silently drops every item past the
  50th; pass an explicit `limit` (and page via `after`) to preserve seeing
  everything.

## [0.3.0] - 2026-09-04

### Changed

- **Breaking:** package renamed from `binnacle` to `binnacle-core`
  (import name `binnacle` → `binnacle_core`) as part of splitting the
  repo into a monorepo (`packages/binnacle-core`, `packages/binnacle-router`,
  `packages/binnacle-ui`). See
  `docs/adr/0001-monorepo-restructure.md`. No logic change.
