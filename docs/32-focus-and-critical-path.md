# 32: a declared top priority (focus) that shapes scheduling along the critical path

Status: design, awaiting maintainer approval (no product code ships with this doc).

A maintainer can already say "work on this first" by hand: launch a
ticket, set priority labels, or reorder a milestone. What is missing is
the fleet response: put as many agents as there are startable tickets on
the critical path to the goal, keep everything else running on what is
left, and keep the plan truthful about whether the new priority changes
a milestone's scope or is a short detour. Today priority is a label per
ticket, `eligibility.milestone_first` orders one project's candidates by
milestone, `Depends on` lines and the board's blocked-by field block a
ticket until its dependency closes, project shares (doc 09) split the
host between projects, and ceilings cap agents. Nothing connects these
into "work toward goal X as fast as the dependency graph allows".

Conventions: module, function and file names quoted below were read from
the tree at design time (`depends_blocked_by` in `github/gh.py`, the
stored `blocked_by` field, `GithubTracker._parse` in
`github/tracker.py`, `BoardReader._concepts` in `github/board.py`,
`ordering.order` with `milestone_first_for`, `admission.admit`,
`korapy decision record`, `korapy snapshot`). Behaviour
not yet implemented is marked PROPOSED; everything else describes the tree
as it stands.

This doc sequences docs 04, 09, 22 and 29; it revises none of them. Doc
04 stays the ordering reference, doc 09 the shares reference, doc 22 the
triage and pipeline reference, doc 29 the wake reference. The notifier
(doc 24) stays the single outbound channel; this doc
only names what it reports through it.

## 0. Scope and non-goals

PROPOSED: one focus record with its verb (section 1), the pure
critical-path computation over the stored snapshot (section 2), the
scheduler's focus-first ordering inside the existing ceilings (section
3), the scope-or-detour dialogue (section 4), the status and dashboard
surface (section 5), and the implementing tickets in order (section 7).

Non-goals: preempting or stopping running agents; exceeding ceilings,
shares, budgets or quota; a second triage policy (doc 22 section 4
stands); a second merge, reviewer or wake path (docs 17, 22 and 29
stand); the notifier's own transport (doc 24); changing what
`admission.admit` or the quota gate decide (focus reorders candidates,
never their verdicts); multi-host arbitration (doc 08 stands: a focus is
per host, like the loop that reads it).

## 1. What a focus is

PROPOSED: a focus is one recorded state object with two named slots,
resolved in exactly one place. Each slot record carries the target (one
ticket ref, a set of ticket refs, a milestone title, or a short goal
sentence), who set it, when, a reason, an optional expiry, and a kind:
`detour` (time-boxed, the previous plan resumes when it lapses) or
`scope` (the milestone itself changes, through the dialogue in
section 4), plus `pending` for the asked-but-unanswered record: `set`
with no kind stores `pending` and asks the scope-or-detour question
first (section 4), and the answer updates the kind to `detour` or
`scope`. While the kind is `pending`, scheduling still follows the
path and milestone edits wait (section 6). A `detour` requires an
expiry: `focus set --kind detour` without `--expires` exits 4 and
changes nothing; a `scope` may carry an expiry but does not require
one. A `set` names its target with at least one of ticket refs,
`--milestone`, or `--goal`: a `set` with no target at all exits 4
and changes nothing, the same fail-closed shape as a detour without
an expiry. Expiry is enforced where the records are read: `focus.current`
treats a slot whose expiry is past as null as of that read (section
4). The `primary` slot holds the top priority; the optional
`secondary` slot holds the short overlap while one goal lands and the
next spins up (section 6). An empty slot is a missing file, read as
null.

One fact, one place: the state object lives as two slot files in the
shared state dir, one per slot, resolved through `paths` beside the
wake state file (doc 29 section 1; the files themselves are described
in section 7), read through one `focus.current` resolver that returns
both slots together. It is not a setting: settings are layered
per-project configuration, while a focus is runtime state with
timestamps and an expiry, and it may span projects (section 6). There
is no per-slot resolver: every reader goes through `focus.current`.
Writes are per-slot atomic (temporary file plus rename on that slot's
file only, the same rule as the onboarding progress file in doc 25
section 4), so a `focus set --slot primary` and a `focus set --slot
secondary` never share a read-modify-write: each writes only its own
file, both updates survive, and a half-written file never reads.
Setting the same slot twice replaces: last write wins per slot, and
the replaced record stays in the focus logbook. That logbook is one
host-level file in the shared state dir beside the slot files,
resolved through `paths` (section 7, T1 names it); the per-project
journals (`korapy coord log`, one journal per project root) never
take focus lines, so a cross-project focus never audits into one
project's journal where the other projects' readers never look.
Clearing one slot goes through the same per-slot path as any other
write: removing that
slot's file (a missing file clears nothing) is per-slot atomic,
races a concurrent `set` on the same slot
with last write wins, and lands one logbook line naming the slot
when it actually clears the slot (clearing an already-empty slot
writes no line).
`clear --slot all` clears primary then secondary as two such per-slot
clears, one logbook line per slot actually cleared, so a concurrent
`set` races only with its own slot's clear and the other slot stays
cleared.

A goal sentence does not resolve itself. The triage agent (doc 22
section 4) maps it to tickets and asks back on the ticket when it
cannot, exactly as triage asks today; an unresolvable sentence never
silently becomes a focus on the wrong tickets.

PROPOSED verb, usable by the maintainer and by a coordinator agent
through the same verb and the same audit trail:

```bash
korapy focus set [REPO#N...] [--milestone TITLE] [--goal TEXT] [--kind detour|scope|pending] [--expires HOURS] [--reason TEXT] [--slot primary|secondary]
korapy focus show [--json]
korapy focus clear [--slot primary|secondary|all] [--reason TEXT]
```

`set` defaults to `--slot primary`; setting the secondary slot while a
primary is active leaves the primary untouched. `clear` defaults to
`--slot all`. `set` with no kind stores `pending` and asks the
scope-or-detour question first (section 4), and the answer updates the
kind to `detour` or `scope`; an explicit kind still records the choice
directly. Every set and every clear that actually changes a slot lands
one logbook line with who, when, what and why; clearing an
already-empty slot writes no line (a missing file clears nothing).

## 2. The critical path

PROPOSED: one pure function over the rows the store already holds, for
example `focus.critical_path(rows, focus)`, beside the existing pure
cores (`ordering.order`, `admission.admit`). It spends no GitHub call on any
path: the edges ride the already-fetched listing (the stored
`blocked_by` refs parsed by `depends_blocked_by`, the board `Blocked by`
column in board mode, the milestone each listing already carries), and
the linked pulls are the row pulls the pass already lists once per
repository under `drive.pulls_max_calls`. A test pins this with refusing
tracker fakes: any call through them fails the run.

Definitions, in dependency order:

- An edge `A blocked by B` means B must close before A starts. The path
  to a focus target T is T plus every open ticket T transitively depends
  on, following `blocked_by` refs and milestone membership (a ticket in
  the focus milestone counts as on-path). For a target that is a set of
  refs or a milestone title, the path is the union over the member
  tickets plus each member's transitive blockers.
- A path ticket is startable now when it is open, it is not claimed,
  it passes the same unheld predicate the gate reads (`policies.basic`:
  none of the hold labels `hold`, `needs-decision`, `needs-hardware`,
  `needs-triage`, no standalone `HOLD` word in the title, no `blocked`
  label, plus the `hold.reason` label read on the ticket and its linked
  pulls), it has no open linked pull (read from the row pulls, or from
  the recorded Status verdict under `--plan`, exactly as the gate does
  in doc 04 section 3), and its stored `blocked_by` edge set releases
  it under the same fail-closed rule the gate applies
  (`drive.blocked_refusal`): a same-repo ref blocks unless that ticket
  reads closed, and any ref naming another repository blocks whatever
  the remote ticket says, even when a stored row for it reads closed
  elsewhere. "Never counted startable" below means never counted
  startable-on-path: an unheld-shaped row that fails this rule is never
  ranked `focus` or `focus-secondary` and keeps today's order with only
  the reason string; its normal eligibility through the gate is
  unchanged, so no gate change ships in T2 or T3.
- The chain length of a ticket is the longest remaining dependent
  chain from it up to the target (following dependents, not blockers:
  in T<-A<-{B,C}<-D, B's length runs B->A->T). The reported length of
  the whole focus is the longest such chain: how many tickets, in
  series, still stand between the fleet and the goal.

Edges that cross repositories and projects resolve through the same
`repomaps` resolvers the drive already reads: a ticket in one project
that blocks a ticket in another still counts for path membership, and
the critical path to a cross-project goal may run through several
projects' tickets. Membership is not startability: a path ticket
carrying any cross-repo `blocked_by` ref keeps normal order as
`focus-unknown` and is never counted startable-on-path, matching the
gate, until that cross-repo ref is removed from its `Depends on` line
(the remote closing does not release it). No gate change ships in T2
or T3; the path shows the cross-repo edge as what would unblock it
(section 5) instead of starting around it.

Cycles fail closed and out loud. A dependency cycle on the path is
reported as `focus-cycle` naming its members, and none of the members
is promoted above the rest: a loop in the graph is a planning defect
for the maintainer, never a scheduling input.

Missing information is never read as independence. A `blocked_by` ref
that resolves to no row, or to a row the store has not synced, is
treated as still blocking and named (`focus-unknown`): the ticket keeps
its normal order and `drive --plan` says why. An unknown edge never
promotes a ticket, for the same reason an unreadable listing never
starts one (doc 04 section 3). The same holds for a ticket whose own
edge set is unknown: only a row whose stored `extra` carries a truthy
`blocked_by_seen` marker counts as positively synced, and only a
positively synced empty edge set counts as unblocked. A row without
that marker (its blockers were never recorded this pass, so falsy
`blocked_by` cannot prove it has none) is named `focus-unknown`, kept
at normal order, and never counted startable-on-path or promoted. A
non-list `blocked_by` value (a raw-text string or any other non-list,
the same shape the gate fails closed on in `drive`) fails closed the
same way here: the row is named `focus-unknown`, kept at normal order,
and never counted startable-on-path, even when the marker is set. Both
row builders write the marker on every listing: `GithubTracker._parse`
in `src/korapy/github/tracker.py` beside `"blocked_by"`, and
`BoardReader._concepts` in `src/korapy/github/board.py` beside
`extra["blocked_by"]` (section 7, T2), including the empty list and the
raw-text cases.

## 3. What the scheduler does with it

PROPOSED: the pass post-sorts focus tickets inside `ordering.order`, the
same shape as the `milestone_first_for` post-sort: required kinds first
(`resume`, `fix`, reviewer takeovers on in-flight work are never
starved by new starts), then startable primary-path tickets (longest
remaining chain first, then today's section-3 order), then startable
secondary-path tickets in the same order, then every other candidate in
today's order. Only startable path rows are reordered and ranked
(`focus` for the primary path, `focus-secondary` for the secondary
path). A `pending`-kind record (section 1) still steers scheduling and
carries the slot rank: a startable primary-path row under a pending
record ranks `focus`, a startable secondary-path row ranks
`focus-secondary`; there is no separate pending rank. Cycle members
(`focus-cycle`) and unknown-edge rows (`focus-unknown`, including
dependents blocked on a cross-repo edge per section 2) keep today's
order and carry the
reason string without a rank, so the reorder is inspectable before
anything starts.

Startable critical-path tickets may take as many agent slots as exist,
up to the project and host ceilings, ahead of other eligible work.
Everything else keeps the remaining capacity and keeps running: the
rest of the fleet is deprioritized, never drained.

What it never does:

- It never stops, pauses or restarts a running agent. New starts only
  (section 6).
- It never exceeds a ceiling, a share, a budget or a quota. Admission
  verdicts, the per-repo cap, the host total with the floor rule, and
  the quota gate all apply unchanged; a quota or load refusal still
  skips the candidate, and exit 75 stays per-candidate with the doc 04
  section 3 handling (a full host still ends the pass at exit 0).
- It never bypasses a hold. A held, foreign-claimed or withdrawn ticket
  is skipped with its usual reason even when it sits on the path; the
  path then shows what would unblock it (section 5) instead of starting
  around the hold.
- It never moves capacity between projects. Shares (doc 09) split the
  host between projects; a focus reorders inside each project's share,
  never across them. A cross-project focus (section 6) promotes path
  tickets in every project it touches, each within that project's own
  ceilings and share.
- It never outranks in-flight work. Required kinds stay first; among
  the remainder, focus outranks `milestone_first`, and the
  non-critical remainder keeps the project's own order (`milestone_first`
  when opted in, today's order otherwise).

## 4. The dialogue

When a focus is set, the coordinator (the triage agent from doc 22, or
the maintainer's coordinator from doc 29) asks once, briefly, whether
the new priority changes a milestone's scope or is a detour, and
proposes the milestone edits it would make as a short diff for approval:
tickets moved or added, a retitle, a due-date change. On yes it applies
the edits through the tracker interface (milestones and tickets go
through the tracker; branches, PRs and merges go through the forge;
only their adapters call `gh`, per AGENTS.md), on no it records the
detour. A `detour` requires an expiry (section 1); when it lapses the
previous milestone order resumes without further action because the
record stops steering the scheduler. Expiry is enforced where the
records are read, at snapshot time and on each pass: `focus.current`
is the one place that does it, treating a slot whose expiry is past as
null as of that read. The read never mutates or deletes the file, so a
lapsed record stays on disk until cleared by hand; `korapy doctor`
lists lapsed records, one row per slot file on disk whose slot reads
as null, for that cleanup, and the clearing `focus clear` writes
the logbook line. There is no background expiry job. Nothing here invents a second decision
path: every question and answer is recorded with `korapy decision
record` (the file under the ops root's `decisions/` dir, the ticket
comment, the `needs-decision` label handling, the logbook entry), so a
later reader finds the scope answer without reading chat.

## 5. Visibility

PROPOSED, all read-only and all in the same words:

- `korapy focus show` reads through `focus.current` and prints the
  record: target, kind, expiry, who set it and when, and the reason.
  A lapsed slot prints as empty, with a pointer to the `korapy
  doctor` row that still names the stored record until `focus clear`
  removes the file.
- `korapy snapshot` (whose sections are the read-only view of the host)
  gains the focus rows: the record above, the critical path with each
  ticket's stage, how many slots the focus holds, and what would
  unblock the next ticket (the first blocked edge, or the first
  `focus-unknown` ref). The dashboard home screen shows the same
  strings, so the `serve` API and `snapshot` never disagree. No new
  status verb is added: `snapshot` plus `focus show` is the read-only
  surface the ticket's "`korapy status`" visibility means.
- The notifier (doc 24) is the single outbound
  channel: it reports a focus that cannot advance (the path is blocked
  on a maintainer decision or on quota), once per blocked set, silent until
  the set changes, the same notify-once rule as the doc 29 park states.

## 6. Questions, each with a recommended default

- May a focus span projects? Recommended: yes. The critical path to a
  goal routinely runs through another project's tickets (a product goal
  blocked on a tooling ticket), and the cross-project edges in section
  2 already resolve. Confining a focus to one project would cut the
  path at the project boundary and schedule around the blocker instead
  of through it.
- Who decides detour versus scope change? Recommended: the coordinator
  proposes, the maintainer confirms, and silence is never consent. The
  coordinator may ask the question and draft the diff (section 4), but
  only an explicit yes changes a milestone; an unanswered question
  leaves the record at kind `pending`, unpromoted for milestone
  purposes, while scheduling still follows the path. Milestones are
  promises to users; a model never rewrites one alone.
- May a focus preempt running agents? Recommended: no, new starts
  only. Stopping a running agent destroys paid work and breaks the
  idempotence the loop is built on (doc 04 section 1); the fleet turns
  over within a few passes anyway, and the next start goes to the path.
- How many foci at once? Recommended: one primary, optional secondary.
  One focus is the common case and the only one the status surface
  must show well; a secondary covers the short overlap while one goal
  lands and the next spins up. Two paths order primary first,
  secondary next, then the rest; anything more is a priority list by
  another name and belongs in labels, not in this feature.

## 7. Tickets, in order

Each is one agent of work with its own tests: pure functions over plain
data, fake stores and fake trackers. No systemd, no network, no model.
The critical path is computed from the stored snapshot on every ticket:
any new GitHub call fails its test.

- T1: the focus record and the verb. Two slot files in the state dir
  resolved through `paths` (`focus-primary.json` and
  `focus-secondary.json`), one `focus.current` resolver returning
  both slots, per-slot atomic writes, last write wins per slot with
  the replaced record in the logbook; `focus.current` is the one place
  that enforces expiry (a slot whose expiry is past reads as null as of
  that read, the read writes nothing, the doctor lists the lapsed file
  for hand cleanup); `korapy focus set/show/clear` with the fields and
  `--slot` handling from section 1. Tests: set, show, clear and replace
  per slot against a fake state dir; setting secondary leaves primary
  untouched; concurrent setters on different slots both survive;
  sequential setters on the same slot converge with last write wins
  (write A, then B, assert B wins with A preserved in the logbook);
  set-vs-clear on the same slot from a slot holding a record
  converges with last write wins both orders (set then clear reads
  null, clear then set reads the set, both lines in the logbook);
  clear-all against a concurrent set on secondary, pinned as two
  deterministic interleavings through a sequencing hook or sequential
  fault injection (never threads): set injected between the two
  per-slot clears converging cleared on secondary, and set after both
  clears converging set on secondary, each converging last-write-wins
  on the raced slot while primary stays cleared;
  a half-written file never reads; clearing an already-empty slot
  writes no line; set with no kind stores `pending`;
  `set --kind detour` without `--expires` exits 4 and changes nothing;
  a `set` with no target at all (no refs, no `--milestone`, no
  `--goal`) exits 4 and changes nothing; an expired slot reads as
  null while its file stays on disk, and the clearing `focus clear`
  writes the logbook line; `show` on a lapsed slot prints empty with
  a pointer to the `korapy doctor` row, and the doctor names each
  lapsed slot file; every set and clear line lands in the host-level
  `focus-logbook.jsonl` beside the slot files. GitHub calls: none.
- T2: the pure critical path plus the sync marker. `focus.critical_path`
  over stored rows: transitive blockers plus milestone members, the
  startable rule from section 2 (a row counts only with truthy
  `extra["blocked_by_seen"]`), chain lengths, cross-repo edges through
  the `repomaps` resolvers, cycles reported as `focus-cycle` with no
  promotion, unknown refs kept at normal order as `focus-unknown`;
  `GithubTracker._parse` (`src/korapy/github/tracker.py`, beside
  `"blocked_by"`) and `BoardReader._concepts`
  (`src/korapy/github/board.py`, beside `extra["blocked_by"]`) write
  `extra["blocked_by_seen"] = True` on every listing. Tests: canned
  rows for each shape (linear chain, diamond, cycle, unknown ref,
  row without the marker such as an unsynced row, never
  startable-on-path (never ranked, normal order kept), raw-text
  non-list `blocked_by` with the marker set (named `focus-unknown`,
  normal order kept, never startable-on-path), one cross-repo edge
  (membership follows it, the dependent keeps normal order as
  `focus-unknown` and is never startable-on-path even when a stored
  row for the remote ticket reads closed, matching the gate), one set
  target (union
  over members plus transitive blockers), one milestone title target
  (members plus transitive blockers), milestone member with no edges
  but with the marker).
  GitHub calls: none, pinned by refusing tracker fakes.
- T3: the scheduler. The focus-first post-sort inside `ordering.order`
  (required kinds, then startable primary-path tickets longest-chain
  first, then startable secondary-path tickets, then today's order),
  the `drive --plan` reasons (`focus`, `focus-secondary`,
  `focus-cycle`, `focus-unknown`), and the never-list from section 3
  (ceilings, shares, quota, holds, exit 75 handling all unchanged).
  Tests: the post-sort against canned candidates including the
  two-path case (primary before secondary before the rest), the pending
  case (a pending-kind primary still orders its startable path first
  with the `focus` rank, per section 3),
  off-by-default byte-identical order with no focus set, a full pass
  where path tickets fill the project ceiling while the rest keeps the
  remainder. GitHub calls: none beyond the pass's existing per-repo
  pulls listing.
- T4: the dialogue. The coordinator's one question, the milestone diff
  proposal, apply-through-tracker on yes, `detour` expiry resuming the
  previous order, every question and answer through `korapy decision
  record`. Tests: scripted yes/no/silence against a fake tracker (yes
  applies, no records the detour, silence changes no milestone); set
  with no kind stores `pending` and the answer updates the kind to
  `detour` or `scope` with milestone edits waiting until answered;
  expiry restoring order with one logbook line on the clearing
  `focus clear`. GitHub calls: only the approved milestone edits (one
  issue or milestone write per accepted diff line), counted in the
  summary line.
- T5: visibility. The `focus show` output, the snapshot focus rows
  (record, path with stages, slots held, first blocked edge), the
  dashboard strings, and the stalled-focus report through the notifier
  seam (doc 24) with the notify-once rule. Tests: rendered
  rows against canned state, once-per-blocked-set notification.
  GitHub calls: none.
- T6: the reference updates. The `korapy focus` row in `docs/commands.md`
  (the table test fails without it the moment the verb exists), the
  generated settings table if a ticket adds a setting, and the guide
  section with parsed shell blocks. Tests: the existing table and
  parser conformance tests cover them; no new tests.

## 8. What changes in the existing docs

In this design's own PR: this doc plus its index row, plus the
`DocsIndex` guard test that keeps every numbered doc visible. That
guard already exists in `tests/test_docs.py`, so no test change ships
here: the ticket's "no code" holds, including test code.

When the implementing tickets land, docs freshness (AGENTS.md) applies
as usual, in those PRs, not here:

- `docs/commands.md` gains one `korapy focus` row (the table test in
  `tests/test_docs.py` fails without it the moment the verb exists, so
  the implementing PR cannot forget it).
- `docs/configuration.md` changes only if a ticket adds a setting; the
  table is generated from the registry, so a new key appears there by
  construction.
- `docs/guide.md` gains a section that walks setting a focus and
  reading the path; every shell block there is parsed by
  `tests/test_guide.py`, so each command shown must resolve through
  the real parsers.
- the README changes only if the pitch, the install or the quickstart
  changes; a focus changes none of those, so the README stays short
  and this section is why.

Options:
1. one primary, optional secondary (recommended)
2. one focus only, never a second
3. per-project foci, no cross-project rank
4. focus may preempt running agents
