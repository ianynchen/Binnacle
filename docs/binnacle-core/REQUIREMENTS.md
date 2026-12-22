# REQUIREMENTS

Requirements for **Binnacle**, a general-purpose decision record and precedent engine
for the sibling projects (meridian, portolan, tradewind, waypoint) and their human
operator. Decisions from any domain — product, architecture, UX, testing, document
modeling, corporate policy — are recorded with rationale and evidence, curated through
a human gate into a durable record, and drawn on as precedent when deciding again.

Grounding: semantica's decision subsystem (`semantica.context`) verified against
source v0.6.7 in the 2026-09-01 session; Apache AGE 1.8.0 + pgvector installed and
smoke-tested on the target host.

## 1. Problem Statement

Decisions are made constantly — by humans in design discussions and by agents
mid-workflow — and then lost: buried in transcripts, chat logs, and memory. When the
same question recurs, the reasoning is reconstructed from scratch, prior rejections
are re-litigated, and contradictory choices accumulate unnoticed. ADR files capture a
sliver (architecture only, humans only, one repo at a time) and offer no querying, no
lifecycle, and no precedent search. Binnacle makes the decision itself a first-class,
queryable, auditable record with a curation gate between working noise and durable
policy.

## 2. Glossary

- **Decision** — one recorded choice: the question faced, the outcome, the reasoning,
  and its evidence. Content is immutable once recorded.
- **Tier** — where a decision lives: **short-term** (the working record; anything may
  land here) or **long-term** (the durable record; entered only through the human gate).
- **Domain** — the subject lane a decision is *about* (architecture, product, ux,
  testing, documents, hiring, …). Drawn from a governed registry.
- **Subject ref** — what a decision *applies to* (a component, product, market,
  document node). A decision with no subject refs applies generally within its domain.
- **Evidence ref** — what supports a decision (a tradewind session, spike doc,
  benchmark, URL).
- **Source** — the system or person that recorded a decision (meridian, portolan, a
  named human, `engine:binnacle`).
- **Actor** — the identity performing a lifecycle transition, typed `kind:id`
  (`human:…`, `agent:…`, `engine:binnacle`).
- **Transition** — one append-only lifecycle event on a decision: (action, actor,
  timestamp, reason). The audit trail is the transition log.
- **Recommendation** — a *pending* transition awaiting a human: pending-promote,
  pending-link, pending-supersede. Recommendations never change the record by
  themselves.
- **Promotion** — the human-gated entry of a decision into the long-term tier:
  verbatim copy of a short-term source, or a **refined** decision the human authors
  at the gate from one or more sources (FR-4.6). Sources are never moved, edited,
  or deleted.
- **Supersede** — a decision replaces another; the old one remains readable, marked
  superseded, linked to its successor.
- **Supplement** — a decision qualifies or extends another that remains current;
  expressed as a relationship, never a status.
- **Conflict** — two current decisions whose outcomes are in tension, surfaced by
  discovery (FR-7.2) as a `conflicts` classification. Resolved only by a human
  (`resolve_conflict`, FR-5.4): a declared winner, a refined decision
  consolidating both sides, or acceptance as a standing, unresolved relationship.
- **Precedent search** — embedding-similarity retrieval (with attribute and
  relationship filters) of prior decisions
  similar to a question at hand, deliberately including superseded and declined
  history.

## 3. Functional Requirements

### FR-1 Recording decisions
- **FR-1.1** Any authorized caller (human via the embedding service, or an agent)
  records a decision into the **short-term tier** with: `domain` (registry-validated),
  `scenario`, `outcome`, `reasoning`, `source`, recording actor, optional
  `options_considered` (rejected alternatives, each with a one-line why), optional
  `consequences`, optional `confidence` (0–1; a triage signal, primarily meaningful
  for agent sources), optional `valid_from`/`valid_until`, subject refs, evidence
  refs, and a free-form metadata escape hatch.
- **FR-1.2** Refs are typed: `Ref(role: subject|evidence, kind, identifier, note)`.
  Kinds are open strings (component, product, market, document, session, url, file, …).
- **FR-1.3 Decision content is immutable.** There is no edit and no delete. A
  correction is a new decision that supersedes the old; junk is `discarded` (hidden
  from default reads, never removed). Physical deletion is out of scope for v1.
- **FR-1.4** Recording MAY declare relationships at write time (`supersedes=`,
  `supplements=`, `partially_supersedes=` targeting existing decisions), subject to
  FR-5's authority rule. `partially_supersedes` is a list of
  `DeclaredPartialReplacement(target, part)` (FR-3.1a): `part` is stripped, and
  blank is a validation error. Every relation a recording declares to an earlier
  decision executes in the recording's own transaction, in the order
  `supersedes`, `supplements`, `partially_supersedes`; a relation kind added later
  follows the same rule. A declared partial replacement is part of the content
  hash (FR-1.6) only when the list is not empty, so a decision that declares none
  keeps the hash it had before the field existed.
- **FR-1.5** The two identity axes are distinct and both required conceptually:
  `domain` (what it is about) and subject refs (what it applies to; absence = general).
  No additional `type`/`category` taxonomy fields exist.
- **FR-1.6 Idempotent recording.** The caller MAY supply the decision id (UUID);
  recording the same id with IDENTICAL content (hash-compared) is a no-op returning
  the existing decision, so agent retries never duplicate; the same id with
  DIFFERENT content raises a typed `IdempotencyConflict` — a divergent write is
  never silently swallowed. Absent an id, Binnacle mints one.
- **FR-1.7 Backfill.** Recording accepts an optional `decided_at` (when the decision
  was actually made — for importing pre-existing decisions such as historical ADRs)
  distinct from `recorded_at`, which is always system-set. Absent `decided_at`,
  they coincide.

### FR-2 Domain registry
- **FR-2.1** Domains live in a governed registry (name + description). Writers MUST
  use a registered domain; an unregistered domain is an error, never an implicit
  creation.
- **FR-2.2** Registry changes (add, rename-description, deactivate) are human-only
  actions and are themselves transition-logged.

### FR-3 Lifecycle, transitions, audit
- **FR-3.1** Every lifecycle event is an append-only transition:
  `(decision_id, action, actor, timestamp, reason?, payload?)`. The transition log is
  the audit trail; a decision's current `status` is a denormalized view of it. "Who
  recorded / recommended / promoted / declined / discarded / superseded, and when" are
  all answered from transitions — no per-action audit columns.
- **FR-3.1a Whole and partial replacement
  ([ADR 0002](../adr/0002-whole-and-partial-replacement.md)).** `superseded` means
  **every ruling in a decision has been replaced**; a decision only ever
  *partially* replaced stays `current`, because it remains the authority for its
  untouched rulings. The two relations are distinct links, never two shades of one:
  - **`SUPERSEDES`** is whole replacement, unchanged. It moves the target to
    `superseded` and keeps every invariant it has today (FR-5.2, FR-5.2a).
  - **`PARTIALLY_SUPERSEDES`** is partial replacement. It carries a `part`
    description — prose for a human, parsed by nothing (ADR 0002) — and is refused
    without one, blank and whitespace-only included. That is input validation, not
    one of FR-3.1b's refusals: an absent part makes the link unreadable rather than
    false. It leaves the target's status untouched.
  Recorded by `partially_supersede(new_id, old_id, part, actor)`, or declared on a
  recording (`partially_supersedes=`, FR-1.4), which runs exactly the same rules
  in the recording's transaction: a long-term target needs a human actor, and an
  agent is refused with `AuthorityViolation` (no queue claim — the queue cannot
  carry `part`); a refusal rolls the whole recording back. It appends a
  `partial_replacement_linked` transition that the status fold ignores, exactly as
  `supplement_linked` does (FR-5.3): the event is audited because FR-3.1 makes
  transitions the audit trail, and an unaudited lifecycle event would be a hole in
  it — but status is a fold over transitions, and this action contributes nothing
  to the fold. Authority follows supplement, not supersede: a long-term target
  requires a human actor, and **no tier symmetry is required** (FR-5.2a governs
  whole replacement only, because only whole replacement ends a decision's force).
- **FR-3.1b Refusals on partial replacement.** Three, and only three. Each rejects
  a statement that cannot be true, never a statement Binnacle merely dislikes:
  - **Self-replacement.** A decision cannot replace part of itself; there is no
    earlier ruling for it to have replaced.
  - **Whole and partial between the same pair, in either orientation.** If B wholly
    replaces A, no ruling of A is in force, so B cannot also replace *some* of them.
    Nor can A replace part of B: B wholly replacing A puts B after A, while A
    replacing part of B would put A after B. Refused in both orientations and in
    either order of recording — so `supersede` carries the check too, not only
    `partially_supersede`.
  - **A mutual partial pair.** A cannot replace part of B while B replaces part of
    A. Replacement needs a ruling that *was in force* and a later decision taking a
    different position; for two decisions authored together neither was ever in
    force first, so the relation is undefined rather than rare, and at different
    times only the later direction is possible. Dates do not enter the test — the
    reciprocal shape is itself the falsehood.
  Partial replacement of an already-`superseded` or `retired` (FR-3.6) decision is **permitted**: a later
  decision may genuinely replace a ruling of a dead one, and whether that is
  worth recording is a judgment Binnacle does not make (FR-5.3).
- **FR-3.1c Reads distinguish the two.** A caller must be able to ask *"is anything
  here still in force?"* and get a true answer, so reads never collapse the two
  links into one notion of replacement. A partially-replaced decision surfaces its
  partial replacers and their `part` text alongside it, as a supplemented decision
  surfaces its supplements (FR-5.3). Per ADR 0002, citing a partially-replaced
  decision means one ruling is gone and **Binnacle cannot tell whether it was the
  one relied upon**; a consumer surfacing this must say so rather than implying the
  citation is broken.
  Reads returning the compact projection (`precedent`, `relevant`) carry a boolean
  marking the decision as partially replaced — the flag, not the `part` text, which
  belongs to the full read. Supplements are deliberately absent from those reads
  (FR-5.3) and partial replacement is not, because the two are asymmetric:
  a missing supplement costs a consumer extra context, while a missing partial
  replacement lets it rely on a ruling that is gone. A `current` status alone would
  then be true and still misleading, which is the failure FR-3.1c exists to prevent.
- **FR-3.2** Short-term statuses: `current | promoted | not_promoted | superseded |
  discarded | archived`. Long-term statuses: `current | superseded | retired` (FR-3.6). `supplemented`
  is not a status (FR-5.3). Temporal expiry is `valid_until`, orthogonal to status.
- **FR-3.3** `not_promoted` means *considered at the gate and declined* (kept as
  signal); `discarded` means *not a real decision* (noise, malformed, duplicate).
  Discard is permitted to the recording actor for its own short-term `current`
  decisions, and to humans for any short-term decision.
- **FR-3.6 Retire** ([ADR 0003](../adr/0003-retire-a-long-term-decision.md)). A
  human can retire a long-term decision that is `current`, with a reason (an agent
  or an engine actor: `AuthorityViolation`; a blank reason: `ValueError`; a
  short-term decision, or a long-term one that is not `current`:
  `InvalidTransition`). The decision gets the status `retired` and a `retired`
  transition: it is out of force, it has no replacement, it stays readable with its
  links, and no act brings it back (`retired` is final). Its open queue items are
  voided in the same transaction (FR-4.3). The act changes the status only: every
  field and every link stays. A retired decision is no target of a replacement:
  `supersede` and a declared `supersedes=` refuse it (`InvalidTransition`), as for
  a `superseded` one. `supplement` and `partially_supersede` (and the declared
  `supplements=`, `partially_supersedes=`) still accept it, because they change no
  status (FR-3.1b, FR-5.3). `precedent(include_dead=False)` drops a retired
  decision; the default keeps it as history.
- **FR-3.4 Auto-archival (the working-set bound).** A short-term decision untouched
  for a configurable age (default 90 days: `current` with no transitions since, or
  `not_promoted` never re-recommended) receives an automatic `archived` transition
  (actor `engine:binnacle`, clock-driven — mechanism, not judgment, per FR-7.3).
  Archived decisions are excluded from default relevance, precedent, and queue reads
  and from precedent search (via status-filtered joins), but remain fully
  retrievable
  (`include_archived`) and re-activatable by a transition. Re-recommendation by
  ANY actor implicitly reactivates regardless of who recorded the decision
  (recommending is harmless — it only feeds the gate); both transitions commit
  together. A decision with OPEN queue items is never archival-eligible — pending human
  attention stops the clock (which also makes FR-4.3's defer safe indefinitely).
  Long-term decisions are never auto-archived. This keeps the active working set
  bounded regardless of total record growth; nothing violates append-only.

### FR-4 Promotion and the review queue
- **FR-4.1** Promotion copies a short-term decision into the long-term tier (new id,
  provenance link to the source; source status → `promoted`). **Only a human may
  execute promotion.**
- **FR-4.2** Anyone — an agent, the engine sweep, or a human — may file a
  **promotion recommendation** on a short-term `current` decision (actor + reason
  recorded). Recommendations from all recommenders land in one review queue.
- **FR-4.3** The review queue lists pending items (pending-promote, pending-link,
  pending-supersede, pending-conflict) with ordering support (age, confidence,
  domain). A human resolves each item: **execute** it (promote for promote
  items; apply the suggested link/supersede for link/supersede items;
  `resolve_conflict` for conflict items — see FR-5.4), **decline/dismiss** it
  with a reason, or **defer** — which simply means leaving it open (open items
  block their decision's archival, FR-3.4). Every resolution is a transition
  carrying `payload.item_id`, actor, and reason. When a decision leaves
  `current` outside the gate (superseded, discarded or retired), its open queue items
  are auto-resolved as `voided` in the same transaction — no item is ever left
  unresolvable.
- **FR-4.4 Direct long-term recording.** A human MAY record a decision directly into
  the long-term tier as one atomic act (semantically: record + promote, both
  transitions logged). Human-only — the gate is preserved; agents always land in
  short-term. Relationships declared on the record (FR-1.4) execute in the same
  atomic act, under the rules of FR-5.2a / FR-5.3 / FR-3.1a; a refused
  relationship refuses the whole act.
- **FR-4.6 Refinement at the gate.** Instead of a verbatim copy, the promoting
  human MAY author a **refined** long-term decision from one or MORE short-term
  sources: content and scope may differ (generalized subject refs — e.g. one
  service's retry decision becomes policy for all remote calls; amended outcome —
  e.g. jitter added to the backoff). The refined decision is a NEW decision whose
  `recorded_by` is the promoting human; every source is marked `promoted` with a
  `PROMOTED_FROM` link, and the promotion transitions carry `refined: true`.
  Immutability holds: sources are untouched, and the diff between source and
  refined content is permanently readable. Consolidating several related
  short-term decisions into one long-term policy is this same act with multiple
  sources. Relationships declared on the refined
  record (FR-1.4) execute in the same atomic act, under the rules of FR-5.2a /
  FR-5.3 / FR-3.1a; a refused relationship refuses the whole act.
- **FR-4.5 Decline is not terminal.** A `not_promoted` decision may later be
  re-recommended and promoted; the earlier decline remains visible in its transition
  log. Terminal short-term statuses are `promoted`, `superseded`, and `discarded`;
  `archived` and `not_promoted` are always revivable. A long-term `superseded` or
  `retired` decision is final.

### FR-5 Relationships between decisions
- **FR-5.1** Relationship kinds: `SUPERSEDES`, `PARTIALLY_SUPERSEDES` (FR-3.1a),
  `SUPPLEMENTS`, `CONFLICTS_WITH`, plus the internal `PROMOTED_FROM` provenance link. Relationships are
  established by: (a) declaration at recording time, (b) confirmation of an
  engine suggestion, (c) post-hoc human curation, (d) `resolve_conflict`'s
  accept path (FR-5.4). Adding a relationship is an append.
- **FR-5.2 Authority rule:** any relationship or status change that mutates a
  **long-term** decision (superseding it, linking it) executes only through the human
  gate. An agent's recorded claim that its short-term decision supersedes long-term
  D executes at promotion time, by the promoting human, in one act. Short-term ↔
  short-term supersession is ungated (it is the working record).
- **FR-5.2a Tier symmetry of supersession.** A long-term decision may be
  superseded only by a long-term decision: directly by a human, or by the
  promoted long-term copy when a pending claim executes at the gate (the
  SUPERSEDES link's `from` side is the long-term copy, never the short-term
  source). Durable policy is never succeeded by working-tier records.
- **FR-5.3** A supplemented decision remains `current`; reads surface its supplements
  alongside it. Binnacle records relationships between decisions; it does NOT
  adjudicate precedence between them (no rules engine) — meaning is resolved by the
  reader and expressed through curated relationships.
- **FR-5.4 Conflict resolution.** A `conflicts` classification (FR-7.2) files a
  pending-conflict queue item naming the two (both-`current`) decisions in
  tension. Resolution is human-only (`resolve_conflict`) and exactly one of:
  - **a declared winner** — when both sides share a tier, executes the item's
    own `supersede` over the other side, under every existing supersede rule
    (tier gate, acyclicity, auto-void of the loser's open items). Mixed tiers
    are handled explicitly rather than refused: a **long-term winner over a
    short-term loser** DISCARDS the loser instead of superseding it (no
    SUPERSEDES link is possible cross-tier, FR-5.2a — but human authority
    already suffices to discard any short-term decision, FR-3.3, so the loser
    simply loses; its open items auto-void the same way a discard's always
    do); a **short-term winner over a long-term loser** is refused —
    `InvalidResolution` pointing at `promote_refined`, the only door a
    short-term decision has into long-term change.
  - **a refined, consolidating decision** — a new, human-authored decision
    that supersedes BOTH sides, legal only when the two sides share a tier
    (recorded long-term, mirroring `record_long_term`, when that shared tier
    is long-term). A mixed-tier pair is refused the same way as the winner
    path above — `InvalidResolution` pointing at `promote_refined` — since
    there is no mechanism for one decision to consolidate across tiers other
    than promotion. Relationships declared on the refined decision (FR-1.4)
    execute in the same atomic act, under the rules of FR-5.2a / FR-5.3 / FR-3.1a;
    a refused relationship refuses the whole resolution, and a declared
    `supersedes` of one of the two sides is not applied twice. Tier symmetry
    holds: a short-term refined decision declaring `supersedes` of a long-term
    one is refused with `InvalidTransition`, not queued as a claim as `record`
    does.
  - **acceptance** as a standing `CONFLICTS_WITH` relationship (no status
    change on either side, a reason required) — the FR-5.3 "meaning is
    resolved by the reader" stance applied to conflicts that are real but not
    (yet) adjudicated.

  `apply_item` never executes a conflict item.

### FR-6 Queries

Consumer → capability map (each row traceable to the FRs below):

| Consumer | Needs | FRs |
|---|---|---|
| Human operator (curation) | review queue, changes-since, domain dossier, full history, lexical + precedent search | 6.4, 6.5, 6.1, 6.2, 6.3 |
| Agent mid-work (via meridian tools) | compact top-N relevance for context injection, precedent check, follow refs by id | 6.7, 6.3, 6.8 |
| Software-factory tasks (TDD generation) | cross-domain current set for a subject + general, as-of filtering | 6.1 |
| Source systems (portolan, …) | list own decisions by source, idempotent existence/batch get | 6.8, 1.6 |
| Auditor | transitions by actor/time, export | 6.5, 6.6 |
| Engine sweep (via ports) | candidate enumeration (unrecommended aging short-term; unembedded backlog; lookalike pairs) | 6.9 |

- **FR-6.1 Relevance:** decisions by domain list (default: all domains — cross-domain
  reads are the norm), status filter (default: current), tier, and subject: the
  relevance query for subject X returns decisions whose subject refs include X **or**
  that are unscoped, within the chosen domains. An optional `evidence` filter narrows
  to decisions whose evidence refs include an exact `(kind, identifier)` match —
  deliberately without `subject`'s "or unscoped" fallback, since evidence is a
  citation, not a scope. An optional `expiring_before` filter narrows to decisions
  whose `valid_until` is before the given time, excluding decisions with no
  `valid_until` (an unbounded decision is never "expiring"). As-of temporal filtering
  honors `valid_from/until`. An optional lexical text filter (substring/keyword over
  scenario/outcome/reasoning) narrows results without invoking semantic search.
  With no `as_of`, "now" is assumed: decisions whose `valid_until` has passed are
  excluded from current-status reads by default. Results are orderable by `sort`
  (`decided_at`, `recorded_at` (default), `last_touched_at` — the most recent
  transition, or `valid_until`) and `order` (`asc`/`desc`, default `desc`).
- **FR-6.1a Multi-subject relevance (deferred, optional):** relevance SHOULD
  accept a set of subjects, OR-matched with the same "or unscoped" fallback, so
  one call answers "decisions about any of these entities". The motivating
  caller is an embedding host that resolves an entity to its full set of
  surface forms (aliases) and needs every decision recorded against any of
  them — see Meridian `DEC-0003` and Portolan decision 0004, where Portolan
  holds the correspondence between its node ids and these refs. **Deferred
  deliberately:** N single-subject calls are correct, and this is a latency
  optimisation to be implemented when per-entity fan-out measures as a
  bottleneck, not before. Binnacle gains no dependency on Portolan either way;
  refs remain self-contained strings and Binnacle MUST NOT store foreign ids.
  `sort="valid_until"` also **filters**, independently of `expiring_before`:
  decisions with no `valid_until` have no position in an expiry ordering, so
  they are excluded from the results (not merely sorted last) — the same
  "an unbounded decision is never expiring" rule as `expiring_before`, applied
  because a caller sorted by expiry rather than because one was requested.
  This means `relevant_count()` (FR-6.10), which takes no `sort`, does not
  agree with a `sort="valid_until"` page's exact count — see its own
  docstring for the workaround. Results are
  returned as a keyset-paginated `Page` (FR-6.10's aggregate calls answer "how many"
  separately — a `Page` carries no total): pass a page's opaque `next_cursor` back as
  `after` to fetch the next page. A cursor is scoped to the `(sort, order)` it was
  minted under; replaying it under a different ordering raises `InvalidCursor` rather
  than silently returning wrong rows.
- **FR-6.2 History:** a decision's full record — content, transitions, relationships,
  predecessor/successor chains — including superseded, declined, and discarded
  entries when explicitly requested.
- **FR-6.3 Precedent:** hybrid search (embedding similarity + graph context) for
  decisions similar to a stated question, across both tiers and all domains by
  default, including superseded/`not_promoted` history — how thinking evolved is part
  of the answer.
- **FR-6.4** Queue reads per FR-4.3, returned as a keyset-paginated `Page`
  (FR-6.1's cursor contract applies, scoped to the read's `order`).
- **FR-6.5 Changes feed / audit view:** transitions queryable by time window, action
  kind, and actor — serving both "what was decided or promoted since T?" (a human
  catching up, an agent rejoining work) and "everything actor A did" (audit). An
  optional `after_id` (a `transition_id`) resumes pagination past a specific
  transition — not merely a timestamp — and MUST be paired with `since` set to
  that same transition's `at`: because `at` defaults to `now()` (transaction
  *start* time), two overlapping transactions can commit in an order that
  disagrees with which one started, so `transition_id` and `at` can sort in
  opposite directions for two rows, and `after_id` alone cannot tell such a row
  from one already seen. This feed still returns a bare list, not a `Page`
  (unlike FR-6.1/6.4) — `since`/`after_id` are plain caller-supplied values,
  not an opaque store-minted cursor.
- **FR-6.6 Export:** any filtered decision set (with transitions and relationships)
  exportable as JSON for portability and inspection: decisions with their refs,
  links, transitions, plus the domains registry (embeddings excluded — derived,
  rebuildable). An import path is v2; Markdown/ADR-file rendering likewise (§5).
- **FR-6.7 Projections.** Every read supports a compact projection (id, domain,
  tier, status, subject refs, and `outcome` truncated to a configurable length —
  default 200 chars; no separate summary field exists) alongside the full record, with
  top-N limits — sized for agent context injection, where full reasoning blobs are
  a token budget hazard. Field selection is explicit, never inferred.
- **FR-6.8 Direct access.** Batch get-by-id (following refs from other systems) and
  list-by-source (a source system enumerating its own decisions), with the standard
  status/tier filters.
- **FR-6.9 Candidate enumeration (for the assist sweeps).** Efficient queries for:
  short-term `current` decisions older than T with no promotion recommendation;
  decisions lacking embeddings (the backfill backlog); hybrid-shortlist pairs for
  relationship suggestion. These serve FR-7.2 and run within NFR-7 targets.
- **FR-6.10 Aggregates and counts.** Three read-only aggregate calls answer "how
  many", which a paginated read alone answers only by walking every page:
  `relevant_count()` mirrors `relevant()`'s filters (domains, subject, evidence,
  status, tier, as-of, `expiring_before`, text) and returns the total matching row
  count; `queue_summary(domains=None)` returns open queue-item counts by kind,
  optionally restricted to `domains`; `domain_summary()` returns every registered
  domain paired with its decision count, including domains with zero decisions.
  `relevant_count()` is deliberately a separate call rather than a field folded into
  `Page`, for two reasons: a `COUNT(*)` costs real work most paginated fetches never
  need, and the count is not a figure consistent with any one page in hand — it can
  drift the moment another writer records or archives a decision concurrently, so it
  is offered honestly as its own call rather than implied to match the page beside it.

### FR-7 Assist layer — LLM suggests, mechanism decides, humans gate
- **FR-7.1** Binnacle core NEVER calls an LLM (sextant DR-2 inherited). It defines
  two ports: `Suggester` (candidate bundles in → classified suggestions out) and
  `Embedder` (text → vector), fulfilled by the embedding service (meridian via
  tradewind's light tier).
- **FR-7.2** Engine assistance produces only pending queue items: relationship
  suggestions (supersedes / supplements / conflicts / unrelated, with
  rationale) over similarity shortlists; promotion-candidate sweeps over
  short-term `current` decisions. `source=engine:binnacle`, never
  auto-committed.
- **FR-7.3** Deterministic mechanisms need neither LLM nor human: expiry by clock,
  registry validation, hybrid shortlisting, queue ordering, auto-archival.
- **FR-7.4 Discovery scales linearly, never quadratically.** Relationship discovery
  MUST be incremental: when a decision is embedded, candidates are its top-k vector
  neighbors (k configurable, default ≤10) surviving structural filters (same domain,
  subject overlap, temporal order, status compatibility); only survivors reach the
  `Suggester`. Work per new decision is O(k); a full-record pairwise sweep is never
  performed. Suggestions below a confidence floor are dropped and each sweep's queue
  contribution is capped, so the review queue stays bounded regardless of engine
  enthusiasm.

### FR-8 Packaging and embedding
- **FR-8.1** Binnacle is a **library** (like tradewind): no daemon, no file/env/global
  reads; initialized with a single caller-constructed config object (database
  connection/DSN, embedder port, options). Multiple independently configured
  instances may coexist.
- **FR-8.2** The embedding service owns authentication and decides which callers may
  invoke which operations; Binnacle enforces *attribution* (actors on every
  transition), not authorization.
- **FR-8.3** Async-first API, mypy-strict, house layering (GUIDELINES.md).

## 4. Non-Functional Requirements

- **NFR-1 Integrity.** Content immutable; transitions append-only; nothing physically
  deleted; every state change attributable to an actor with a timestamp. The record
  must be able to prove what was believed, by whom, when.
- **NFR-2 Honest assistance.** No suggestion, however confident, mutates the record;
  the gate is structural (enforced in the write path), not conventional.
- **NFR-3 Semantica-informed, dependency-optional.** Semantica's decision subsystem
  (verified against source v0.6.7) is the design reference, not a mandated
  dependency: adopt a specific piece only where it demonstrably reduces effort. For
  the v1 single-store design (NFR-4) that baseline is **zero semantica dependency**
  — own typed model, own relational store, vector precedent search directly on
  pgvector. Revisit adoption (its graph stores, hybrid `DecisionQuery`, `conflicts`
  module) when the §5 v2 triggers fire.
- **NFR-4 One database, one store.** PostgreSQL with pgvector — no additional
  infrastructure (Postgres 18 + pgvector verified on the target host). Both tiers
  live in relational tables; relationships are a `links` table queried with
  recursive CTEs; embeddings in pgvector span both tiers. **Nothing is stored in
  two places and every lifecycle act is one transaction in one store.** Apache AGE
  is deliberately NOT used in v1 (§5): a graph layer would duplicate structure for
  a marginal ranking boost and shallow traversals a CTE already answers. The active
  working set is kept fast by partial indexes over non-archived rows — never by
  moving bytes out of the database.
- **NFR-5 Scale honesty.** Designed for thousands of *active* decisions, not
  millions: correctness and auditability over throughput. Two mechanisms bound the
  working set as the total record grows without limit: the §5 scope rule (no
  operational event logging keeps junk out) and FR-3.4 auto-archival (age moves the
  stale out). NFR-7's targets bind to the active working set (archived excluded).
- **NFR-6 House standards.** mypy strict, ruff, import-linter layering, TDD, exact
  pins for semantica (pre-1.0 — expect churn behind the facade).
- **NFR-7 Performance.** Targets at the design scale of 10,000 decisions /
  100,000 transitions, measured store-side on the target host (excluding any
  `Embedder`/`Suggester` port latency, which belongs to the fulfilling service):

  | Operation | Target (p95) | Measured (design scale)* |
  |---|---|---|
  | Record a decision | < 250 ms (never blocks on embedding — see below) | — |
  | Relevance query (FR-6.1) | < 200 ms | — |
  | Single-decision history (FR-6.2) | < 100 ms | — |
  | Precedent search, store-side (FR-6.3) | < 500 ms | — |
  | Queue read (FR-6.4) | < 200 ms | — |
  | Changes feed (FR-6.5) | < 200 ms | — |
  | Promotion (copy + edges + transitions) | < 500 ms | — |
  | `relevant_count()` (FR-6.10) | < 200 ms | 0.0013 s |
  | `queue_summary()` (FR-6.10) | < 100 ms | 0.0008 s |
  | `domain_summary()` (FR-6.10) | < 100 ms | 0.0019 s |
  | `relevant(sort="last_touched_at")` (FR-6.1) | < 200 ms | 0.0261 s |

  \* Measured by the seeded perf test (`tests/db/test_perf.py`) at NFR-7's design
  scale (10,000 decisions / 100,000 transitions); per §5.4, this bounds only that
  configuration. Not (yet) recorded in this table for the pre-existing rows above —
  those figures existed only as the test run's own printed output before this task.

  **Write/embed decoupling:** recording completes without calling the `Embedder`;
  embeddings are backfilled asynchronously (a decision is precedent-searchable
  once backfilled, relevance-queryable immediately). A slow or unavailable
  embedding service must never stall decision capture. Targets are verified by a
  seeded perf test in the suite (house pattern: generous CI bound over the
  measured local number).

  **Export baseline (for `binnacle-router`'s streaming decision).** A full,
  unfiltered export at the same design scale produces 28.5 MB of JSON in 0.61 s
  (measured by the same seeded perf test). Export carries no NFR-7 target of its
  own — the number exists because `binnacle-router`'s own spec explicitly defers
  its "should `/export` stream?" decision to it.

## 5. Out of Scope

- **An operational audit log for source systems.** Portolan's per-item curation
  dispositions, waypoint's visit records, meridian's job events stay in their own
  systems' provenance. Binnacle stores decisions worth *consulting later* — rationale
  with reuse value — not high-volume operational events.
- **Authorization** (roles, per-domain ACLs) — the embedding service's concern.
- **Precedence adjudication** between overlapping decisions (FR-5.3).
- **Physical deletion / retention purges** (revisit if compliance ever requires).
- **Demotion.** No un-promote: a mistaken promotion is corrected by superseding the
  long-term decision, keeping the mistake visible.
- **Notifications.** Alerting on queue items is the embedding service's concern
  (jobs/UI), not the library's.
- **v2 candidates, named for later:** hierarchical scope registry
  (company → department → team inheritance); `DecisionContext` snapshots
  (entity_snapshots / risk_factors) as structured attachments; decision extraction
  from transcripts; Markdown/ADR-file export rendering (JSON export is v1, FR-6.6);
  cold offload of archived short-term decisions to columnar files (e.g. Parquet) —
  unnecessary at design scale (partial indexes already exclude archived rows from
  hot-path cost) but made trivial by the relational tiers if the record ever
  reaches millions of rows; **graph layer (Apache AGE) with semantica's graph
  machinery** — adopt when structural queries outgrow recursive CTEs or when
  graph-context ranking measurably improves precedent quality; the relational
  record + `links` table can populate a graph at any time.

## 6. Open Questions

- **OQ-1** ~~Facade serialization details~~ **Resolved (2026-09-03):** moot — v1
  has no semantica dependency (NFR-3), hence no facade; the typed model writes
  directly to the relational schema.
- **OQ-2** ~~Queue storage~~ **Resolved (2026-09-03):** relational (queue and
  transitions tables; ARCHITECTURE §4).
- **OQ-3** ~~Embedding model choice~~ **Resolved (2026-09-03):**
  `nomic-embed-text-v1.5` (768 dimensions, 8192-token context, Apache-2.0) —
  local, free, offline-capable, comfortable on the target host. Chosen for the
  long context: precedent similarity lives in the *reasoning*, and an 8k window
  embeds a full decision (scenario + outcome + reasoning) without silent
  truncation, which 512-token models cannot. Implemented as the embedder-side
  `Embedder` adapter (binnacle stays model-ignorant behind the port; tests use a
  deterministic stub). A future model change is one dimension migration plus
  re-embedding the record — cheap at this scale.
- **OQ-4** **Fleet embedding convention (open, 2026-11-06).** Where Binnacle is
  embedded alongside Portolan (Meridian `DEC-0004`), the two corpora must share
  one embedding model and dimension, or cross-corpus retrieval has to fuse two
  incommensurable score scales. Portolan currently declares `vector(1536)`
  against Binnacle's 768. The convention is to be **driven by Portolan's
  language requirements** — its multilingual retrieval with canonical-English
  summaries may need a model `nomic-embed-text-v1.5` does not serve — rather
  than by defaulting to whichever shipped first. On Binnacle's side this is a
  **config change, not code**: `embedding_dim` is templated into
  `0001_schema.sql` at migration time and preflight-checked against the
  column's typmod, so adopting a different dimension is one config value plus
  re-embedding a small corpus. Settle it before either corpus has volume.
  Related: one shared **as-of contract** — what "valid at T" means for a fact,
  a decision, and a superseded thing — for which Binnacle's implementation is
  the reference and Portolan conforms (Portolan decision 0004).

## 7. The Life of a Decision — a narrative walkthrough

The FRs above are the contract; this section is the story they add up to, following
one decision end to end and then touring every consumer. (Normative text lives in
§3/§4; where this section and an FR disagree, the FR wins.)

### 7.1 The moment of recording

An agent inside a meridian workflow, mid-task, settles something: *"portolan
ingestion calls will retry with exponential backoff, capped at 3 attempts."* It
records a decision. What it MUST bring: a **domain** from the registry
(`architecture`), the **scenario** ("how should transient ingestion failures be
handled?"), the **outcome** (the choice itself), the **reasoning**, and its
identity (**source** `meridian`, actor `agent:meridian/<session-id>`). What it
SHOULD bring: **options considered** ("fixed-interval retry — rejected: thundering
herd on recovery"), a **subject ref** (`component:portolan-ingest` — this governs
one component, not the world), an **evidence ref** (`session:<id>` — the analysis
that led here), and a **confidence** (0.8 — its own assessment, used only for
review triage). Optionally a caller-minted decision id (retry-safe) and, when
importing an old ADR, the historical `decided_at`.

What lands in storage, atomically: one row in `decisions` (`tier=short`,
`status=current`), its `refs` rows, and a `recorded` transition carrying actor and
timestamp. The decision is immediately findable by domain/subject/status queries;
its embedding is computed asynchronously minutes later, after which it also
surfaces in precedent search. Nothing about recording waited on an LLM, an
embedding call, or a human.

### 7.2 The working life (short-term tier)

Later that session the approach changes — batching makes retries unnecessary. The
agent records the new decision declaring `supersedes` on the old one: the old row
stays, `status=superseded`, linked to its successor; the working record now tells
the truth about both the path and the destination. At workflow end, the agent files
a **promotion recommendation** on the surviving decision ("this is standing policy
for ingestion, not session detail") — a queue item, nothing more. A malformed
duplicate it accidentally logged gets `discarded` (its own recording, its own
session — allowed), hidden from every default view, deleted from none.

Meanwhile the nightly sweep (a meridian job) embeds the backlog, k-NN-shortlists
lookalikes, has the light-tier LLM classify pairs, and files its own suggestions —
`proposed_by engine:binnacle`, capped, confidence-floored. It also nominates aging
short-term decisions that smell like policy. Its output is queue items and only
queue items.

### 7.3 The gate

You open the review queue (meridian UI, phone, morning coffee). Each pending item
shows the compact projection — outcome one-liner, domain, subjects, recommender's
rationale, confidence — sortable oldest-first or shakiest-first. For the backoff
decision you tap **promote**. In one transaction: a long-term copy is created
(`PROMOTED_FROM` link back to the source), any pending claim it made against a
long-term decision executes now (that's the only door such claims can pass
through), the short-term source flips to `promoted`, the queue item resolves, and
every step lands as a transition under your name. For another item — an agent's
"we should use tabs not spaces" — you tap **decline with reason**:
`not_promoted`, kept as signal, re-recommendable if it ever stops being noise.
When *you* make a deliberate durable decision yourself, you skip the queue: direct
long-term recording, one atomic act, still fully transitioned.

### 7.4 The durable life (long-term tier)

Months pass. The backoff decision is consulted dozens of times (§7.6). Then the
platform adopts a message queue and a new decision **supplements** it ("backoff
stands; queue-fed ingestion additionally uses dead-lettering") — the original stays
`current`, readers see it with its supplement alongside. A year on, a redesign
**supersedes** it outright: new decision, link, `superseded` status — executed by a
human, because every long-term mutation is. It never vanishes: "why did we ever do
backoff?" remains answerable, with the original reasoning, evidence, and the whole
transition history intact. A temporary waiver recorded with `valid_until` simply
expires by clock — no ceremony. Nothing in either tier is ever edited in place;
corrections are new decisions that supersede, visibly.

### 7.5 Old age

Short-term decisions nobody touched for 90 days — never recommended, or declined
and never revisited — are `archived` by the clock sweep: out of default queries,
the queue, and the hot indexes; still there under `include_archived`; instantly
revivable by a re-recommendation. The active working set stays small no matter how
long the record grows. Long-term decisions never auto-archive — a human let each
one in, and only a human supersedes it out.

### 7.6 Who uses decisions, and how

- **You, curating**: the morning queue; the weekly changes feed ("what was decided
  or promoted since Monday?"); a domain dossier before a design discussion ("all
  current architecture decisions touching portolan-ingest — and their history");
  the audit view when something looks off ("everything `agent:meridian/*` promoted—
  wait, agents can't promote; prove it" — the transition log does).
- **Agents, working**: before proposing a design, a precedent check ("prior
  decisions about retries?") returns the current backoff policy *and* its
  superseded ancestor — how the thinking evolved is part of the answer. Before a
  task, a compact top-N relevance pull for its subject and domains is injected
  into context — one-liners, not reasoning blobs, because context is a budget.
- **The software factory**: TDD generation pulls the current cross-domain set for
  its subject — architecture + testing + product decisions governing
  `order-service`, plus the unscoped generals — as-of today.
- **Source systems**: portolan lists its own policy decisions (`source=portolan`)
  to display alongside its curation UI; anything holding a decision id resolves it
  by batch get.
- **The engine**: enumerates its own work — unembedded backlog, aging
  unrecommended decisions, lookalike pairs — through indexed candidate queries. It
  reads everything and decides nothing.
- **The record itself**: exported as JSON whenever you want a backup or to hand
  the decision history to something that will never speak to binnacle.
