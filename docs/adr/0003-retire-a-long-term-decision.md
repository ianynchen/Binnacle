---
id: "0003"
title: "Retire a long-term decision"
status: accepted
date: 2026-12-22
deciders: [human:ianynchen]
---

# ADR 0003: Retire a long-term decision

Status: Accepted
Date: 2026-12-22

## Context

A long-term decision could leave `current` only through a replacement:
`supersede` moves it to `superseded` and links it to its successor (FR-3.2,
FR-5.2a). `discard` and `archive` refuse a long-term decision (FR-3.3, FR-3.4).

Meridian's one-time pass finds long-term decisions that are about nothing that
exists any more: the subject is gone, and no decision replaces them. Binnacle 0.7.0
has no act for this. The only options were to leave a dead decision `current`
(which is false, and every `current` read returns it) or to invent a fake
successor (which is also false).

## Decision

Add one act, `retire(decision_id, actor, reason)` (FR-3.6), and one long-term
status, `retired`.

- Only a human retires, with a reason that is not blank.
- Only a long-term decision with status `current` can be retired.
- The act changes the status only and appends a `retired` transition. Every field
  and every link stays. Open queue items of the decision are voided in the same
  transaction.
- `retired` is final. No act brings it back. To bring the subject back, record the
  decision again.
- A retired decision is no target of a replacement: `supersede` and a declared
  `supersedes=` refuse it. `supplement` and `partially_supersede` (and their
  declared forms) still accept it, as they accept a `superseded` target, because
  they change no status (FR-3.1b).
- Router: `POST /decisions/{id}:retire`, body `{"reason": "..."}`.

## Consequences

- The long-term tier has a third status: `current | superseded | retired`.
  `superseded` still means "replaced"; `retired` means "out of force, no
  replacement".
- `retired` is final, like `superseded`. This keeps the state machine small and
  the audit trail simple.
- The default reads are unchanged: a retired decision stays readable with its
  links, and `precedent` keeps it as history by default. `precedent(
  include_dead=False)` drops it, as it drops `superseded`.
- Not in this change: an act to bring a retired decision back; a Retire button in
  binnacle-ui. If a partial replacer of X is retired, the link stays as history
  and no status of X changes.
