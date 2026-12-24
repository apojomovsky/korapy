# 34: batch related tickets into one pull request

Status: design, awaiting maintainer approval (no product code ships with this doc).

Some tickets belong in one pull request: they are short, they touch
the same part of the code, or they come from the same parent review,
and tackling them separately costs a review and a merge each, plus
conflicts between sibling branches. Measured on one day: about ten
identical review findings were filed for the same change, several held
lows named the same file, and eight workers each paid the full
test-lane wait for one-line fixes. Today the loop has no notion of
this: every ticket gets its own worker, its own branch and its own
pull request.

Conventions: module, function and file names quoted below were read
from the tree at design time (`drive.py`, `eligibility.py`,
`backfill.py`, `ordering.py`, `worktrees.py`, `launch.py`,
`prompts.py`, `why.py`, `snapshot.py`, `settings.py`,
`reviewrecord.py`, `board.py`, `tracker.py`, `hold.py`). Behavior not
yet implemented is marked PROPOSED; everything else describes the
tree as it stands.

This doc sequences docs 04, 18, 22 and 28; it revises none of them.
Doc 04 stays the ordering and gating reference, doc 18 the area-lock
reference, doc 22 the pipeline reference, doc 28 the
conflict-scheduling reference. It depends on the backfill, the
invariants work and the required-reviews design the ticket names,
since all three change what the loop picks up: batching reads the
pool those three leave behind and never re-decides what they own.

The four ticket questions map to sections: the signal source is
section 1, the size cap is section 2, old tickets joining is section
1 (the pool has no cutoff), launch and review are sections 3 and 4.

## 0. Scope and non-goals

PROPOSED: one pure pair scorer over the ticket pool (section 1), the
batch shape, cap and exclusions (section 2), the batch state and the
launch path (section 3), the combined brief and the per-member review
(section 4), the `why` and dashboard surface (section 5), and the
implementing tickets in order (section 6).

Non-goals: changing the eligibility interface
(`eligible(rows, *, now)` keeps its shape, policies never form
batches); changing what `admission.admit` or the quota gate decide (a
batch gates member by member through `drive.gate`, never around it); a
second merge path (the loop reuses `merge.run_merge` under the
per-repo lock); cross-repo batches (one pull request spans one
repository, so every member names the same tracker repo); changing
what a review record means or who writes it (doc 17 stands);
preempting or stopping running agents.

## 1. The signal: derived by default, tags override

Decision: derived signals form batches, explicit tags override the
score (ticket option 3: derived by default, tags override). korapy's
own repository carries no area labels to lock on, so the scorer reads
what every ticket already carries: its title, its body, its labels
and its priority. The pass holds all four in hand: the store items
carry bodies (`board.Item.body`) and the policy rows carry the rest
(`row_from_item` builds `TicketRow` from the same items), so joining
each row with its item's body costs zero GitHub calls. `TicketRow`
itself gains no field: the scorer reads a narrower PROPOSED view.

### 1.1 The scorer

PROPOSED: one pure view plus one pure helper beside the existing
pure cores (`classify_stuck`, `area_hold`, `backfill.pick`):

```python
@dataclass(frozen=True)
class BatchTicket:
    repo: str
    number: int
    title: str
    body: str
    labels: tuple
    priority: str

def batch_score(a: BatchTicket, b: BatchTicket) -> int: ...
```

Inputs only: two views from the same tracker repo, built by one pure
constructor from the joined (row, body). No tracker, forge, clock or
settings access inside; the threshold stays in the caller, resolved
through `settings` like every other drive tunable.

Score parts, summed:

- shared parent pull request named in both bodies: +3. This is the
  measured case: identical review findings filed against one change
  name their parent review. The implementation ticket surveys current
  open bodies first and the extractor matches only the observed
  `parent PR` line shapes, pinned by fixtures; bodies naming
  different parents, or no parent shape at all, score nothing here.
  The fixture set carries one observed shape per supported variant
  plus a free-text parent mention the extractor must not match, so
  the measured case only batches when its bodies carry a pinned
  shape.
- shared file path named in both bodies: +2 per shared path, capped
  at +4. The extractor reads only `touches:` lines through the one
  shared touches parser (the repo-rooted path shape doc 28 section
  3 proposes: repo-rooted paths, trailing slash for directories, no
  globs), never whole bodies, so a prose path mention scores
  nothing here. A shared directory prefix of a named file counts
  as shared, the same equality-or-prefix rule the declared paths
  check uses. The doc 28 shape is itself PROPOSED, so the scorer
  fixtures pin the shape (one `touches:` path plus one prose-path
  mention the extractor must not match) and the implementation
  waits on that parser landing, or vendors the identical shape
  with a test asserting the copies agree.
- overlapping project area: +1. Areas are the project's own coarse
  areas (`eligibility.area_paths` under the configured prefix, same
  overlap rule as `area_hold`: equal or one a strict prefix). Two
  tickets in one area touch the same part by the project's own
  declaration. Label areas only; the board `area` field is ignored,
  the same precedence doc 18 sets.

PROPOSED threshold `drive.batch.threshold`, default 3: a shared
parent alone batches, a shared file plus a shared area batches, a
single shared area alone does not. Weights are module constants
beside the scorer (pinned by the score-table test); only the
threshold is a setting.

### 1.2 Size

PROPOSED: one pure helper beside the scorer:

```python
def batch_size(ticket: BatchTicket) -> int: ...
```

Size is the priority weight plus the acceptance count, both capped:
high counts 3, normal 2, low and backlog 1, plus the number of
checklist lines in the body capped at 3. A PROPOSED total budget
`drive.batch.size_budget`, default 8, caps the batch: three low
one-bullet fixes score 6 and batch, two normal two-bullet fixes score
8 and batch, three normal two-bullet fixes score 12 and do not. Size
is estimated, never read from the worker: a member that grows
mid-flight is handled by the split-out in section 4, not by
re-scoring.

### 1.3 Grouping, and why old tickets join for free

PROPOSED: one pure grouping per project, after eligibility and
before gating, over the in-hand rows joined with their item bodies:

```python
def batch_groups(rows, bodies, *, threshold, max_tickets, size_budget, states) -> tuple: ...
```

`states` is the stored-states map `drive.blocked_refusal` reads (a missing map fails
closed like that helper). The grouper threads it into `batchable`
below, so the predicate sees the same stored-states input as the
gate's dependency-block check.

Rows group by tracker repo first (batches never cross repos), pairs
score in sorted `(repo, number)` order, and greedy grouping takes the
highest-scoring pair first: a ticket joins at most one batch, a batch
holds at most PROPOSED `drive.batch.max_tickets` (default 3) members
within the size budget, and every leftover stays a single candidate.
Grouping is deterministic for the same rows, so every pass reaches
the same batches without stored state.

An old ticket joins exactly like a new one because the pool has no
cutoff: the scorer compares every open row with every other open row
in the repo group, whether filed today or two weeks ago. A stale
ticket that gains a new match batches on the next pass with no
backfill, no resync and no special casing. Cost is pure CPU over
in-hand rows, grouped by repo so cross-repo pairs never score.

### 1.4 Override tags

PROPOSED: two labels parsed by one pure helper beside the scorer.
`batch:with:#n` forces the pair regardless of score; `batch:never`
opts the ticket out of every batch. A forced pair still passes the
section 2 exclusions: the tags override the score, never safety. An
unresolvable `batch:with:` ref (closed, missing or foreign repo) is
ignored with a journal line, never an error. Forcing is pairwise and
never transitive (A forcing B and B forcing C forms no A-C link on
that account; each forced pair competes on its own), and forced pairs
still obey the cap and the size budget: the grouper seats forced
pairs first in sorted `(repo, number)` order, and a forced link that
would push a batch past `max_tickets` or the size budget is left out
of the batch with a journal line naming the dropped link, so two
passes form the same batches from the same pool.

## 2. Shape, cap and exclusions

A batch is 2 to `drive.batch.max_tickets` members (default 3) in one
repo within the size budget. PROPOSED: one pure predicate beside the
scorer, `batchable(row, *, states) -> bool`, refusing (it reads
the `TicketRow`, which already carries the claim, pulls, state and
ownership fields, plus the grouping-threaded `states`
above; grouping checks it on each row before scoring that row's view):

- rows with a non-empty `agent` claim: never contains a claimed or
  running ticket, like the gate's claim routing (a running worker
  always holds a claim, and a lingering claim after a crash still
  refuses, so no unit listing is needed);
- rows with an open linked pull: the pull carries the ticket, the
  same refusal as the gate's fresh-start check;
- rows closed, withdrawn (`eligibility.merged_pull` non-None) or
  externally owned;
- rows the dependency block would refuse (`drive.blocked_refusal(row,
  states)` non-None): a blocked member would stall the batch;
- rows carrying the `needs-decision` label, `design`, `security` or
  public-interface marks (PROPOSED `drive.batch.exclude_labels`,
  default `"design,security,public-interface"` as one comma-separated
  string: only the comma-splitting shape is shared with
  `drive.backfill.classes`, whose validator accepts priority names
  alone, so the batch key needs its own validator accepting label
  names): judgment and sensitive work never batch;
- rows with `priority:urgent`: urgent is the maintainers' alone and
  never waits for a batch to fill;
- research rows (the `research` label in `iface.RESEARCH`): a
  research ticket finishes as a Findings comment, never a pull
  request.

A batch is dropped when any member stops being batchable: the next
pass re-groups from the in-hand rows, so a claim, a close, a new label or a
fresh linked pull dissolves the batch with a journal line and each
member continues alone. A withdrawn or blocked member dissolves it
at once. Transient gate skips (load, quota, branch-green) only delay
the batch, up to PROPOSED `drive.batch.max_gate_waits` (default 3)
consecutive passes where the formed batch gates all-transient-skip;
past that the batch dissolves with a `batch-dissolved` journal line
naming the blocking member and code, and the members compete singly
again. The count is consecutive formed-but-unlaunched passes for one
deterministic `batch-` member-set id, keyed on that id and never on
the provisional per-pass `drive-` claim id (`mint_agent` hashes the
epoch seconds, so a fresh `drive-` id every pass could never reach 3
consecutive passes), read off the journal that already carries the
batch events: no new state file. Only a `batch-launched` or
`batch-dissolved` line for that same `batch-` id resets the count;
single-ticket launches elsewhere and passes that never form the batch
neither reset nor advance it. The counted passes are the ones that
emit a `batch-formed` line for that id followed by an
all-transient-skip gate with no launch of that id.

## 3. Batch state and the launch path

Batch identity needs no stored mapping: the id derives
deterministically from the sorted member refs as `batch-` plus the
first 12 hex characters of the sha256 over the `|`-joined
`repo#number` strings (the same hex-digest shape `backfill.body_hash`
pins), so recompute-per-pass reaches the same id and the journal
(`batch-formed`, `batch-dissolved`, `batch-launched`) is the
continuity record. One less state file, one less resolver. This
`batch-` id names the batch in the journal, the `why` output and the
`batch-waiting` skip lines; the per-member claim id is the separately
minted `drive-` id below, which is what the area re-check excludes.

Launch is one worker, one branch, one pull request:

- Mint one id before gating. The pass mints once
  (`drive.mint_agent` on the lead repo and number, the `drive-`
  managed prefix every row-keyed reader already trusts) and carries
  that id through gating as the batch's provisional holder. Minting
  before the gate is load-bearing: at gate time no member carries
  the id yet, so without the provisional holder the re-check below
  would see two same-area unclaimed rows and each member would
  area-refuse its fellows.
- Gate as a unit. Every member gates through the same `drive.gate`
  with kind `start`; all must proceed or nothing launches. Members
  of a formed batch are withheld from single starts that pass (the
  pass marks them batch-waiting with a `batch-waiting` skip line
  naming the batch), so a half-gated batch never leaks two workers
  into the same files. When the batch dissolves, members compete
  singly again as today.
- Claim every member with the minted id. The pass calls
  `store.claim` per member with the same id it gated with.
  Per-ticket claims keep the id-keyed readers working unchanged:
  claim routing, review takeover and the area lock all key on
  `row.agent`. In hub mode each member is proposed in
  turn with the one id; on any conflict the already-granted members
  release best-effort, mirroring the `_mint_claim` grant-then-release
  path, so a half-granted batch never fences the next pass.
- One worker maps to N member tickets for liveness through the lead.
  The worker runs on the lead unit and heartbeats the lead ticket
  only: registry entries are keyed by unit name with one ticket each,
  so one unit cannot heartbeat one entry per member. The liveness
  readers key on the ticket, not the id: the stuck sweep resolves
  each claim through `entry_for_claim` by `(repo, number)` and checks
  a live unit for that same ticket, so a member with no entry and no
  unit of its own would verdict `restart` while the worker is
  healthy. PROPOSED: the sweep, the finished-claims scan and the hub
  heartbeat's liveness read group in-hand claims by the shared minted
  `drive-` holder id from the claim step (no regrouping, no bodies,
  no `batchable` check: regrouping post-claim rows could never reform
  because `batchable` refuses every claimed row, and the sweep path
  never holds bodies). The lead is the lowest member number, as in
  the branch step. While the lead unit is live with a fresh lead
  entry, non-lead members sharing the lead's holder id never verdict
  `restart` (they watch at most); the hub heartbeat keeps renewing
  one entry per member claim as today (it already iterates store
  claims, never registry entries); the finished-claims scan resolves
  every member sharing the holder id through the lead ticket's
  registry entry, so members with no entry of their own still read
  finished when the lead entry is finished. The pinning tests use a
  fake registry with a healthy lead (live unit, fresh entry) and
  member claims carrying the same minted `drive-` id with no entries
  and no units of their own: no member may verdict `restart`, and a
  finished lead entry resolves every member sharing its holder id as
  finished.
- The area re-check excludes the batch's own id. Doc 18's claiming
  loop re-runs `area_hold` with same-pass rows added to the holder
  set; batch members would otherwise refuse each other (member one
  holds the shared area while member two gates). PROPOSED: the gate
  and the re-check skip holders carrying the batch's provisional
  (then claimed) agent id the way `drive.area_refusal` already skips
  the candidate's own row, the same synthetic-holder pattern doc 18
  sets. Same-area serialization thus becomes cooperation: one worker
  in the area, no lock contention, where today two tickets would
  serialize across two workers.
- One branch, created as the lead's. `worktrees.branch_for` ties a
  branch to one ticket number (`_check_branch` refuses any other), so
  a batch branch is always created as one member's branch; the lead is
  the lowest member number, deterministically. When a revert-in-place
  re-scope keeps the existing branch after the lead leaves, the
  creation-time name persists and ownership passes to the new lowest
  member without a rename: the owner is then the lowest remaining
  member, not the number in the name, and the loop carries the
  existing branch forward instead of re-deriving it from the new
  lead's number. The branch-number check stays creation-only: it runs
  where a launch creates or finds a ticket's branch by that ticket's
  number (`branch_for`, `ensure_worktree`), and a kept branch gets no
  check against its new owner. Asked for the new lead's number,
  `ensure_worktree` never finds the kept branch (and refuses it when
  named), so step 2 carries the worktree forward without that lookup.
  The worktree is created for the lead; every member keeps its own
  scratch dir
  (`paths.ticket_scratch_dir` stays the one resolver) and the brief
  names each one.
- Held members release through the backfill path. A held member
  launches only via `backfill.release` (release comment included),
  and each released member counts against `drive.backfill.max_per_day
  like any other release: leaving held state costs the same batched
  or alone.
- A member that turns out blocked leaves the batch: its claim
  releases and the rest continue only after the worker re-scopes the
  shared diff to the remaining members through send-back findings:
  revert the leaving member's hunks and stay on the existing branch
  (the name persists and the new lowest member owns it under the kept
  name; the loop carries the branch forward per the rule above,
  never re-derived), or move the rest to a fresh
  branch when the hunks no longer separate cleanly (the remaining
  members reapply the lowest-number lead rule, so the new lowest
  member owns the fresh branch). The loop never
  edits the live worker's worktree itself (doc 28 section 2). Dropping
  a member is a deletion from the brief's per-member checklists
  (section 4 keeps them separate), but the diff and the body need the
  same treatment: the PR body is re-rendered to name only the
  remaining members, and merge needs every remaining member's
  approving record at the re-scoped head.

## 4. The combined brief and the per-member review

PROPOSED: the worker prompt renders once through `prompts.render`
with a `batch` value block carrying the member refs and titles, each
member's acceptance checklist copied verbatim (no rewording, no
bullet merging), and each member's scratch dir. The PR body names
every member with a closing line each, so one merge closes every
member; the ship step reads the body through a PROPOSED pure forge
helper that reports the body's closing set per member (backed by the
adapter's close-keyword reader, the same seam `forge.linked_issues`
already carries) and refuses a body that does not close every
remaining member, and the worker fixes it like any other send-back
finding. No loop-side closing-line string check: only the adapters
know the reference syntax, so the loop never matches `Closes #N`
shapes itself.

Review checks each member's acceptance separately. The reviewer
handover (doc 04 section 3) is unchanged; the reviewer prompt carries
the same per-member checklists, and the verdict is recorded per
member ticket at the shared head (`reviewrecord` keys records by
repo, number and commit, so per-member records at one head are
natural). Findings against one member send back the same worker with
that member's findings; when a member cannot land, the loop splits it
out (its claim releases, its record stays non-approving) and merges
the rest only after the worker re-scopes the shared diff to the
remaining members through send-back findings: revert the split-out
member's hunks and stay on the existing branch (the name persists
and the new lowest member owns it under the kept name; the loop
carries the branch forward per the section 3 rule, never
re-derived), or move the rest to a fresh branch when the hunks no
longer separate cleanly (the remaining members reapply the
lowest-number lead rule, so the new lowest member owns the fresh
branch), and re-render the body to name only the
remaining members. The loop never edits the live worker's worktree
itself (doc 28 section 2). The re-scope
commit resets per-member approval: approvals recorded before it do
not carry across it, so the reviewer re-verifies each remaining
member against the smaller diff and merge requires every remaining
member to hold an approving record at the re-scoped head, composing
with the required-reviews design: per-member approval sets union,
none implied by another. Merging the old head with only the
remaining members' approvals would merge the split-out member's code
while its ticket stays open.

## 5. Surfaces, exit codes and docs

PROPOSED: `korapy why <ticket>` names the batch the ticket belongs
to (members, the score reason: shared parent, shared files, shared
area, or the forcing tag), and for a withheld member names the
batch plus the member whose gate verdict blocks it with that
member's skip code. The snapshot drive section names formed batches
only through the existing `batch-waiting` waits rows beside the
existing `skipped_by_reason` counts (no new snapshot key), and the
journal carries the three batch events. The dashboard names a batch through
the existing waits path only: withheld members already emit one
`batch-waiting` waits row each naming the batch, which the dashboard
renders like any other wait, so no new snapshot key ships that the
dashboard's strict drive-view validation would ignore. Exit codes
are unchanged: batching only ever withholds a start (a skip, exit 1
semantics kept), and no new exit meaning ships.

PROPOSED settings, registered beside the scorer's owning module (the
way `drive.backfill.*` keys live in `backfill.py`) so the generated
table in [`configuration.md`](configuration.md) picks them up:
`drive.batch.enabled` (default false), `drive.batch.threshold`
(default 3), `drive.batch.max_tickets` (default 3),
`drive.batch.size_budget` (default 8),
`drive.batch.max_gate_waits` (default 3) and
`drive.batch.exclude_labels`
(default `"design,security,public-interface"`). Migration is
default-off: disabled forms zero batches, and a test pins that a
pass with the default resolves no batches. Docs freshness on
implementation: the `why` row in [`commands.md`](commands.md) gains
the batch line; this doc stays the record.

## 6. Implementation tickets, in order

The ticket's acceptance split, after approval:

1. The scorer. The `BatchTicket` view with its pure constructor,
   `batch_score`, `batch_size`, `batchable`, the tag helpers and
   `batch_groups` beside the existing pure cores, with fixture tests
   for every acceptance case: same file, same parent review (after a
   survey of current open bodies, with fixtures pinning each observed
   parent shape and a free-text mention the extractor must not
   match), different components, a stale ticket joining a new one, a
   size over the cap, a forbidden label, a claimed member, a member
   that becomes blocked, a `touches:` file the extractor scores plus
   a prose-path mention it must not score, and a body the joined view
   drops (score loses its file and parent signals). Zero GitHub
   calls; in-hand rows and item bodies only.
2. The batch state and launch path. Deterministic ids, mint-before-
   gate with the provisional holder exclusion, gate-all gate,
   batch-waiting withhold, one-id claims with the area re-check
   exclusion and hub grant symmetry, lead branch (its name kept after
   a revert-in-place re-scope, section 3), held release
   through backfill, all-transient dissolve past `max_gate_waits`,
   journal events. Tests with a fake store, fake claims and a fake
   hub: members gate singly when dissolved, the second member never
   area-refuses the first (mint precedes the gate), a lost hub race
   releases the granted members, a batch that gates
   all-transient-skip dissolves past the cap, a fake-registry
   stuck sweep with a healthy lead (live unit, fresh lead entry) and
   member claims carrying the same minted `drive-` id verdicting no
   member `restart`, and a fake-registry finished-claims scan where
   member claims carrying the same minted id with no entries of their
   own resolve finished via the lead entry. Zero GitHub calls.
3. The combined brief and review. The `batch` prompt block with
   verbatim checklists, the reviewer per-member checklist,
   per-member records at one head, worker-performed re-scope through
   send-back findings on split-out, merge with every member named and
   approved. Tests with fake launch, reviewrecord and forge seams.
   GitHub cost of the ship step is the unchanged per-merge price from
   doc 19.
4. The override tags and surfaces. Tag parsing in the grouping
   caller, the `why` batch lines, the `batch-waiting` waits rows as
   the dashboard surface (no new snapshot key, no new dashboard key),
   the commands reference line, and this doc's status
   update. Tests render pure data; the `why` test pins the
   withheld-member line and a dashboard test pins that a formed batch
   renders its `batch-waiting` waits rows.

## Options:

1. Derived signals by default, tags override (recommended)
2. Explicit tags only, no derived scoring
3. Derived signals only, no overrides
4. Do nothing: every ticket keeps its own worker

Approval note: option 1 above is the ticket's option 3, not the
ticket's recommended option 1 (derived signals only). The override
tags (`batch:with:`, `batch:never`) are a deliberate addition: the
score cannot see everything (a maintainer's judgment call, a silent
dependency), so tags override the score but never the section 2
safety exclusions. Approving this design signs off on the tags too;
if the maintainer wants derived-only, section 1.4 and step 4 shrink
to a tag-less scorer.
