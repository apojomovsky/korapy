# 22: the loop owns the pipeline

Status: design, awaiting maintainer approval (no product code ships with this doc).

Today a coordinator does the mechanical steps around every pull
request: queue a reviewer, read its verdict, send blocking findings
back to the worker, resume a worker on red CI, file the low-severity
leftovers, merge an approved green PR, and watch for stalled tickets.
When that coordinator is away nothing moves. These steps are rules,
not judgment, so the loop should own them for every registered
project (issue mode and board mode), and a triage agent should own
intake. Implementation waits for approval and follows the tickets in
section 8.

Conventions: module, function and file names quoted below were read
from the tree at design time (`drive.py`, `reviewrecord.py`,
`merge.py`, `mergecli.py`, `takeoff.py`, `launch.py`, `tracker.py`,
`hold.py`, `decision.py`, `src/korapy/prompts/triage.md`). Behavior not yet
implemented is marked PROPOSED; everything else describes the tree as
it stands.

## 0. Scope and non-goals

PROPOSED: one stage model per ticket with one pure transition
function (section 1), the send-back, lows, limit, alert and merge
rules (section 2), the gap list against what the coordinator does
today (section 3), triage-agent intake with a design stage (section
4), cross-project filing boundaries (section 5), and the migration
that retires the coordinator's mechanical daemon (section 6). The
implementing tickets in section 8 carry tests and per-pass GitHub
call counts.

Non-goals: changing what a review record means or who writes it
(doc 17 stands); a second merge gate (the loop reuses
`merge.run_merge`); a second reviewer path (handover per doc 04
section 3 stands); judgment calls (section 4 names what stops for the
maintainer); touching the coordinator lease, journal and event queue,
which stay project-owned building blocks per `00-design.md` section
2 item 11.

This design revises two non-goals of doc 04 section 0: "merging (a
maintainer merges)" and, for intake mechanics only, "triage policy
(projects own it)". Policy stays project-owned (vocabularies,
thresholds, the decision flow); the mechanical steps move into the
loop. The implementing PRs amend doc 04 accordingly.

## 1. Stage model: one field, one transition function

PROPOSED: each store row carries `pipeline_stage`, a loop-owned
field like the claim and the agent (`00-design.md` field ownership:
korapy wins the agent fields), plus `pipeline_updated_at` (epoch
seconds), `fix_rounds` (resumes spent against the current review
head), and `stalled_alert_key` (the last stalled alert as
`<stage>@<epoch>`, null when none is outstanding; section 2, ticket
4). Unclaimed tickets carry no stage (null); claiming sets
`working`.

Stages, in pipeline order:

| Stage | Meaning |
| --- | --- |
| `working` | a managed claim holds the ticket; a worker round is in flight |
| `in_review` | worker finished; a reviewer holds the claim (handover) or is awaited |
| `sent_back` | verdict or CI failed; a fix round was ordered (resume requested) |
| `verdict_ready` | an approving record exists; the loop waits for green checks |
| `merging` | checks green; the loop holds the per-repo merger lock and merges |
| `done` | merged (or closed); terminal, claim released |
| `stuck` | the stuck sweep voted restart and the budget is spent, the fix-round limit fired, or a merge refused; recoverable, records the head it stopped at; a new green head releases it, otherwise waits for the maintainer |
| `needs_design` | design-first ticket; a design round runs before any worker round |

PROPOSED: one pure function over plain data, for example
`pipeline.advance(stage, event) -> (stage, action)`, beside the
existing pure cores (`classify_stuck`, `needs_reprompt`,
`severity_rank`). Events are derived once per pass from reads the
pass already makes: claim liveness, the review-record grade against
`drive.fix_round_threshold` for the observed head, the linked-pull
checks state, the hold labels, decision clearance (a decision-store
entry recorded plus the `needs-decision` label gone, both read by
the existing decision check; derived only for `stuck` and
`needs_design` rows), and, for a `needs_design` row, whether a
design round is in flight or a design is already recorded (the
design-round output the triage `design_first` mark awaits). A
pending checks read derives no event at all: the pass waits without
calling `advance`. When several conditions fire at once the pass
derives exactly one event, in this order: `merged / closed` first
(a hand-merged ticket releases even when held or against a pending
block record), then the hold check (a held row derives no event at
all: it keeps its stage and takes no action until the label
clears), then `decision cleared`, then the record grade, then the
checks state, then `worker finished` (or `design due`), then limit
fired from the counter. The budget-spent half of the last column
never derives from reads: it applies at execution, when the launch
path refuses a fix round the pass just ordered (section 2), so the
two halves never race for one cell. A stuck row records the head
it stopped at; a new head with green checks derives `head green`
for that row only, moving `stuck` back to `sent_back` with the
count reset, so the next pass looks at it again. The same head
never releases, whatever the checks say, and a new head with red
or pending checks stays stuck. Rows that predate the recording carry no head and never
release on it: the pass adopts the head it reads as the row's
recorded head and keeps `stuck`, so only a later new head with
green checks releases them. Without a baseline the pass cannot tell
a review-findings stick from a checks stick, and a findings stick
needs a new head. Each pass runs the stuck
sweep after the no-checks repair: the gate listing skips
`needs-decision` rows, so first the pass lists the missing stuck
keys through the same one-listing-per-repo map inside what is left
of the pulls budget (past which it stops and reports the cap like
the gate listing), then every stuck row with exactly one open
linked pull reads that pull fresh (one single-PR read per row
inside the pass's pulls budget, past which the sweep stops and
reports the cap), and a new head with green checks releases
through the one step with one `unstick` journal entry; anything
else keeps `stuck`. A move to `stuck` on the fix-round limit
records the head the limit fired at (the `apply_sendback` writer),
so the release has something to compare against. The send-back
execution that orders that move is not wired into the pass yet:
until it is, no running pass code moves rows to `stuck`, and the
sweep releases rows recorded outside the pass. Derivation is scoped to the
row's stage: the pass only derives events with a non-dash cell in
that row (plus `merged / closed` and the hold check, which apply
everywhere), so an impossible event reaching `advance` means a
derivation bug, which the raise makes visible. Actions are a closed
set: `none`, `request_review`, `request_fix_round`,
`request_merge`, `request_design`, `release`, `flag_stuck`,
`flag_stalled`, where `request_design` is the one new action
(ticket 7) and the rest the pass already performs. A
`needs-decision` label write always rides an action, never beside
it: `flag_stuck` carries the limit and refusal writes
(section 2), and the design-recorded `none` carries the section 4
write once per recorded design. The pass
derives events,
calls `advance` per row, and executes the actions through the
existing seams (`launch.resume`, the reviewer handover,
`merge.run_merge`, the outbox). No second decider: eligibility still
only asks, the gate still refuses, and `advance` is the one place
that moves a stage. The counter step rides the same call: the pass
also hands in the stored review head, the stored `fix_rounds`, and
the observed head, and the one pure step returns the new counter
with the new stage (section 2 states the order), so the increment
and the reset cannot interleave.

The transition table (rows: stage, columns: event, cells: next
stage / action):

| Stage | worker finished | record block | record approve | checks red | checks green | merged / closed | budget spent / limit fired | decision cleared | design due | merge refused |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `working` | `in_review` / request_review | - | - | - | - | `done` / release | - | - | - | - |
| `in_review` | - | `sent_back` / request_fix_round | `verdict_ready` / none | - | - | `done` / release | - | - | - | - |
| `sent_back` | `in_review` / request_review | `sent_back` / request_fix_round | `verdict_ready` / none | - | - | `done` / release | `stuck` / flag_stuck | - | - | - |
| `verdict_ready` | - | `sent_back` / request_fix_round | - | `sent_back` / request_fix_round | `merging` / request_merge | `done` / release | - | - | - | - |
| `merging` | - | - | - | `verdict_ready` / none | `merging` / request_merge | `done` / release | - | - | - | `stuck` / flag_stuck |
| `stuck` | - | - | - | - | new head, green: `sent_back` / none | `done` / release | - | `sent_back` / request_fix_round | - | - |
| `needs_design` | design recorded, `needs_design` / none (needs-decision once, section 4) | - | - | - | - | `done` / release | - | `working` / none | `needs_design` / request_design | - |

A dash means the event cannot arrive in that stage; `advance`
raises rather than guessing, so an impossible event is visible
instead of silently absorbed. Containment is per row: the pass
wraps each row's derive-plus-`advance` step in its own handler, so
a refusal (or any row-local error) is caught per row, logged with
the ticket, stage and event, keeps that row's stage, and the pass
continues with the next row. A single poison row never aborts the
pass. A maintainer override anywhere is the `hold` label (section 2): a
held row keeps its stage and takes no action until the label
clears.

## 2. Rules

Every rule below reuses a loop-owned piece: the reviewer handover
(doc 04 section 3 step 2), the review record (doc 17), the merge
gate (`merge.run_merge` with the per-repo lock), the restart budget
(`restart_allowed`, `RESTART_BUDGET` per ticket per sliding 24
hours), the stuck sweep (`classify_stuck`, `handle_stuck`), the
outbox and mirror for tracker writes, and the journal plus the
snapshot drive section for visibility.

Blocking findings go back as a resume carrying the findings. A
`block` verdict, or any finding at or above
`drive.fix_round_threshold`, orders exactly one fix round through
the normal launch path (doc 04 section 5 already opens it: claimed rows start through the existing launch path).
PROPOSED: the resume message carries the verdict plus the finding
lines (severities and locations), built by one renderer beside the
existing `prompts.review_record_command` builder, so the worker
sees what to fix without re-reading the record. Send-back
resumes reuse the live session through the resume seam and never
consume the restart budget (`restart_allowed`: only stop-plus-launch
restarts and fresh launches count, per doc 04 sections 4 and 5 and section 10 ticket 8); a
fix round that cannot resume and launches fresh consumes one budget
unit like any fresh launch. The two limiters are independent and
either moves the row to `stuck`: the fix-round limit fires in the
transition, the restart budget fires in the launch path before any
launch, applied by the same pass that ordered the fix round. When
the pass executes `request_fix_round` and the launch path refuses
on a spent budget, the pass applies `sent_back` to `stuck` at once
(with the `needs-decision` outbox write and journal line from the
limit rule), so a refused row never sits in `sent_back` with no
event. Increment and reset are one atomic transition on (observed
head, event), computed inside the same `advance` call: a new
observed head resets the count to zero first, then the event's
increment applies, then the limit check runs on the result.
Reset-then-increment in that order, never the reverse, so a head
change racing a send-back can neither evade nor double-count the
limit. Before the round is counted, the pass checks the ticket's
worktree for local commits ahead of the remote branch: the first
resume with commits ahead carries the push notice instead of
findings and the round is not counted, and the next resume with the
same state counts. The check is a pure decision over the ahead
count, the dirty flag and the last resume reason, with the git read
behind the existing seam; an unreadable tree resumes as today.

A red CI goes back with the failing check names. While
`verdict_ready`, the pass reads the linked pull's checks through
the forge seam (the same checks read the merge gate reports). A
failing row moves the stage to `sent_back` and the resume carries
the failing check names, not the whole log. A `pending` checks row
is a wait, never a fix round: pending derives no event (section 1),
so the stage stays `verdict_ready` and
the pass moves on (the one-shot pass model per doc 04 section 1;
the next tick re-reads). No `--wait` inside the pass: the pass
never holds the merge lock while polling.

Lows are filed once per review. Findings below the threshold become
one follow-up ticket per review, continuing the existing "review
lows" practice, with the reviewed head SHA and the finding lines
in the body. Dedupe key is (tracker repo, ticket number, review
head). PROPOSED: one small state file beside the restart budget
(for example `drive-lows-filed.json` under the state dir, resolved
through `paths`, one fact one place) records filed keys, and the
lows step is the set's single owning reader. Before each create
the pass checks in this order: the set, then the listing (the
head-SHA body lines), then it creates with the SHA line in the
body, then it writes the set; a listing hit backfills the set with
no create. The marker line rides the create call itself, so create
and marker are atomic and only the set write can lag: a retry
landing between create and set-write sees the marker and files
nothing twice. Precedence: the filed-set decides;
the head-SHA line in the body is audit and the rebuild source, never
a second vote. On disagreement outside a rebuild the set wins and
the pass logs. A lost file fails closed toward one duplicate at
most: on a missing file the pass pages through the full open-lows
listing per repository (following the tracker's paging until no
next page remains, however many calls that takes), parses the
head-SHA lines from their bodies to repopulate the set, and only
then resumes filing. A retry against the same head never re-files.

A fix-round limit and a stalled-stage alert. PROPOSED: one setting
`drive.max_fix_rounds` (default 3), resolved in one place like
`drive.fix_round_threshold`. Past the limit the stage moves to
`stuck` with the head it stopped at recorded, the loop stops
resuming, and the pass applies the
`needs-decision` label through the outbox (one batched tracker
write) with a journal line. A later push moves the head: green
checks at the new head move the row back to `sent_back` with the
count reset and one journal line naming the head, while the same
head or red checks keep it stuck. PROPOSED: one setting
`drive.stage_age_s` (default 86400 seconds). A ticket sitting in a
waiting stage (`in_review` with no record, `sent_back` with no
fresh claim, `verdict_ready` with no advance, `merging` with a
refused lock or pending checks, `needs_design` with no design round
in flight) past that age gets one journal line once per stage
(fire-once below) and one row in the snapshot drive section per
pass while it waits (`stalled`, with the stage and the age). No
label and no comment: the alert surface is the journal and the
snapshot, which the notifier design consumes. PROPOSED: the row
carries `stalled_alert_key`, null when no alert is outstanding,
else `<stage>@<epoch>` of the last alert. The pass writes the
journal line only when the age is crossed and the key's stage
differs from the current stage (or the key is null), then sets the
key; the snapshot row still prints every pass (current state, not
an event). Any stage advance clears the key, so the next wait
alerts again. A stalled ticket still advances the moment its
awaited event arrives.

Merge when the review approves and CI is green. From `merging` the
pass calls the existing `merge.run_merge` in-process with the
loop's forge adapter (GithubForge over the paced runner, behind the
same retry that waits out resets per doc 19 section 1), the head
pinned to the approved review head, under the same per-repo merger
lock `korapy merge` takes (a lost race is exit 2, recorded, never
retried in the same pass). Merge preconditions are unchanged: the
record check, unresolved threads, the ticket link, the test-file
rule (section 3). A lost lock race and pending checks in `merging`
derive no event: the stage is kept and the next pass re-reads. A
`run_merge` refusal (a moved head, or a failed precondition on the
approved head, including a late block record tripping the record
check) derives `merge refused` for that row in the same pass and
moves `merging` to `stuck` with the refused head recorded and
one journal line naming the cause; the `needs-decision` label routes
it to the maintainer, whose
clearance returns the row via `sent_back` (section 1). A merged
head moves the stage to `done` and
releases the claim.

A maintainer override looks like a label. `hold` keeps the stage and
blocks every action (existing hold semantics: skips, resume
refuses). `needs-decision` likewise blocks the pass and routes to
the existing decision flow (`decision.py`): a decision entry plus
label removal is derived as `decision_cleared` on the next pass,
which moves `stuck` back to `sent_back` and `needs_design` to
`working`. Until the decision clears the stage is kept. The
clearance-ordered fix round counts against `fix_rounds` like any
other fix round (the same reset-then-increment on the observed
head applies), and the launch path still enforces the restart
budget, with a budget refusal applying the `stuck` move at once.
The pass re-derives the resume payload from the record and
checks, and for a row the merge step had refused it carries the
recorded refusal cause (the journaled cause from the merge rule)
plus the clearing decision entry text, so a still-approving
record with green checks never resumes the worker with empty
instructions.
`priority:urgent` stays the maintainers' alone and is never set by
the loop.

## 3. What the coordinator does today that the loop does not

For each duty: covered already, needs a ticket, or not needed.

- Board-mode handover. Covered (#789, "fix(drive): board mode
  plans a fresh start for a ticket whose worker finished and whose
  PR is open", now closed): the board-mode path no longer plans a
  fresh start where the issue-mode path hands a finished worker to
  a reviewer. This design adds no second handover; the loop reuses
  the one handover. The open handover-adjacent ticket #776
  ("review lows from #761 ... finished workers hand over") covers
  plan-output display and follow-up recovery paths, no pass
  behavior, so it does not block this verdict.
- Model pinning on resume. Needs a ticket, already open (#458,
  "resume with --profile/--runtime silently drops launch-time
  --runtime-config extras"): resume with launch-time profile and
  runtime options must carry the launch profile, or a resumed round
  runs on the wrong model. The section 2 send-back resumes depend
  on it only on the restart fallback: session-reuse resumes never
  rebuild from a profile, so the #458 drop is off their path, but a
  fix round that launches fresh must carry the recorded profile.
- Ship-time merge and push through the hooks. Covered: the merge
  step calls the same `merge.run_merge` core `korapy merge` calls,
  under the same lock and preconditions, so no second merge path
  appears. Worker pushes still run the project's own hooks
  (pre-push included); the loop never pushes a branch itself, so
  there is nothing extra to route through hooks.
- `Depends on` blockers. Covered: the gate already skips a ticket
  whose stored `blocked_by` refs name an open ticket (doc 04
  section 3 step 1), reading the already-fetched body at no new
  cost.
- Test-file recognition. Covered: the merge gate already requires
  a diff touching a test file, touching only documentation, or
  carrying the `no-tests` label (`prose.is_test_path`).

## 4. A triage agent for intake

Today the triage role is a prompt template
(`src/korapy/prompts/triage.md`, in `prompts.ROLES`): it reads one ticket and
proposes labels and a priority, never closing or editing. PROPOSED:
the loop launches a triage agent for every new issue carrying the
`needs-triage` label (which the `basic` policy already refuses, so
untriaged issues never start work), one per issue, under the
project's profile and ceiling like any other role.

The triage agent writes a machine-readable triage record, one JSON
file per issue beside the session leaves (the review-record
precedent: the agent proves its verdict in a file the loop reads,
never in prose the loop parses). PROPOSED fields: `type`,
`priority`, `area`, `dependencies` (as written, bare and qualified
refs), `splits` (title plus body sketch each), `design_first`
(bool), and either the verdict or exactly one `question` it needs
answered. The loop applies the verdict through the tracker
interface only: labels via `add_label`/`remove_label` through the
outbox (batched by the mirror pass), splits via one new tracker
method (for example `Tracker.create_issue`), which is the one
public-interface addition in this design. Lows filing (section 2)
and splits share the idempotency rule under the section 2
precedence: the local applied-set decides, the marker line in the
body is audit and rebuild, so a retry files nothing twice.
PROPOSED: the splits applied-set is a sibling file beside the
lows set (for example `drive-splits-filed.json` under the state
dir, resolved through `paths`, one fact one place), keyed by
(tracker repo, source issue number, split ordinal); a created
split carries a marker line naming its source issue and ordinal in
the created body, so create and marker are atomic. Before each
split create the pass checks the splits set, then the listing
marker, then creates, then writes the set; a marker hit backfills
the set with no create, so a retry landing between create and
set-write files nothing twice.
Precedence and rebuild match section 2: the splits set decides,
the marker line is audit and the rebuild source (page the full
listing, as for lows), and on disagreement outside a rebuild the
set wins and the pass logs.

What it may decide alone: the type, priority and area from the
project's declared vocabularies; dependency links as `Depends on`
lines; splitting one report into several tickets; marking a ticket
design-first. What stops for the maintainer: anything the maintainers kept
for themselves per AGENTS.md (a public interface change, a new
dependency, anything that spends maintainer-only approval), plus
any `question` the agent records, which the loop turns into a
`needs-decision` label through the outbox instead of labels.

Design-first tickets get a design stage. A ticket the triage marks
`design_first` (for example a `needs-design` label) enters
`needs_design`, never `working`: the loop runs one design round on
the ticket branch (ordered as `request_design` when the pass derives
`design due`, section 1), and when the design round finishes
(`worker finished`) the pass
applies `needs-decision` pointing at it. The write lands once per
recorded design: a later pass that sees the same recorded design
with the label already present takes `none` with no new write,
so a retry files nothing twice. The existing decision
flow approves it (a decision entry plus label removal); only then
does the stage advance to `working`. Designs stay maintainer-approved;
the loop only moves the paper.

## 5. Filing across projects, and the boundaries

A maintainer working in one project who finds a feature request or
bug report against another project files an issue in that
project's tracker. No special mode, no cross-project command: the
tracker's own issue filing, through the paced verbs (doc 19
section 2) once they land, so the spend stays inside the shared
bucket.

An agent never edits a repository other than its ticket's. It never
opens a worktree, branch or pull request elsewhere, and never
writes to another tracker. A defect an agent finds in another
repository becomes a comment on its own ticket (or a section in its
outcome), never a direct filing: the triage agent turns that note
into a ticket in the right repository on the next intake pass. The
loop itself may file across the projects it drives (it holds every
driven tracker adapter in one pass), but agents act only inside
their ticket's repository. External items stay read-only throughout
(`00-design.md` field ownership; the existing `external` refusal).

## 6. Migration: retiring the mechanical daemon

The coordinator's daemon retires duty by duty, never by flag day.
Each row names the loop duty that replaces it and the proof that
the replacement holds:

| Coordinator duty today | Loop replacement | Proof to retire |
| --- | --- | --- |
| queue a reviewer per finished worker | reviewer handover (doc 04) in both modes | handover rows observed in `drive --plan` for issue and board rows |
| read the verdict, send blocking findings back | section 2 send-back with findings in the resume | resumes carrying findings observed; no hand-written send-backs for one release cycle |
| resume a worker on red CI | section 2 red-CI send-back with check names | red-CI resumes observed with named checks |
| file the lows | section 2 once-per-review filing with the head-keyed set | one release cycle with no hand-filed lows tickets |
| merge an approved green PR | section 2 merge step on `merge.run_merge` | merges observed under the per-repo lock; no hand merges for one release cycle |
| watch for stalled tickets | section 2 stalled alert in journal and snapshot | stalled rows observed and consumed |
| triage new issues | section 4 triage agent with the triage record | `needs-triage` queue drains without hand triage |

The daemon retires only when every row's proof holds on a host the
maintainer names. The lease, journal, follow-ups and event queue
stay: they are project-owned building blocks, not mechanical
duties.

## 7. Per-pass GitHub call counts

The stage derivation itself costs nothing new: claim liveness is
store-local, the review record reads local session dirs, and the
pulls index already rides the existing per-repository listing (doc
04 section 2). Added costs per pass, worst case:

- send-back resumes (findings or red CI): zero tracker calls; one
  local unit resume through the existing launch seam. The red-CI
  verdict needs the checks read it already prices: one forge
  checks read per tracked pull per pass.
- lows filing: zero per pass once filed (the local set
  short-circuits); one tracker issue create per review with lows,
  plus one full paged listing per repository only when the set
  file is missing.
- fix-round limit and stalled alert: zero; the `needs-decision`
  write rides the existing outbox batch, and the alert is journal
  plus snapshot only.
- merge step: the `pr-merge` price from doc 19 section 5 (3 calls
  for squash, 4 for a merge commit) per merged PR, plus the lock
  file, which is local. A refused merge costs the failed attempt
  plus the batched `needs-decision` write.
- triage intake: per untriaged issue, the existing sync rows plus
  label writes through the outbox batch, and one issue create per
  approved split. No per-pass polling cost once triaged.

## 8. Implementation tickets, in order

1. Stage model: the `pipeline_stage`, `pipeline_updated_at` and
   `fix_rounds` store fields, the pure `advance` over plain data
   with the section 1 table, and the impossible-event refusal.
   Tests with plain data: every table cell (including
   `decision_cleared` from `stuck` to `sent_back` and from
   `needs_design` to `working`, `design due` from `needs_design`
   to `needs_design` with `request_design`, and `merge refused`
   from `merging` to `stuck`), the refusal branch, a
   pending-checks-derive-nothing case, the derivation precedence
   order, and a hold-keeps-stage case. No new GitHub calls.
2. Send-back resumes: the findings renderer beside
   `review_record_command`, the resume message carrying verdict
   plus findings, and the atomic `fix_rounds` reset-then-increment
   on (observed head, event) from section 2. Tests with a fake
   `launch.resume` at the existing seam: block verdict resumes once
   with the findings text, red CI resumes with the failing check
   names, pending checks never resume; a decision-cleared resume
   after a refused merge carries the recorded refusal cause plus
   the decision text and still counts against `fix_rounds`; a head
   change racing a send-back neither evades nor double-counts the
   limit; the joint case with the budget: a session-reuse resume
   consumes no budget unit while a fresh-launch fallback consumes
   one. No new GitHub calls (checks reads already priced).
3. Lows filing: the head-keyed filed set in the state dir, the
   once-per-review filing continuing the "review lows" shape, the
   section 2 precedence (the set decides, the body line is audit
   and rebuild), and the missing-file rebuild that pages the full
   listing and parses head-SHA lines from bodies. Tests with a
   fake tracker: filed once per head, never re-filed on retry, a
   set entry with no body marker still skips (the set wins), a
   retry between create and set-write sees the listing marker and
   backfills without creating, and a multi-page rebuild
   repopulates the set (one listing call per page). One issue
   create per review with lows.
4. Limit and alert: the `drive.max_fix_rounds` and
   `drive.stage_age_s` settings, the `stuck` move with the
   `needs-decision` outbox write, the `stalled_alert_key` field,
   and the fire-once journal line plus the per-pass snapshot
   stalled row. Tests with a fake clock: limit fires once, alert
   fires past the age with no second journal line on the next
   pass, and clears on advance; the joint case with ticket 2: a
   row past the fix-round limit and out of restart budget moves to
   `stuck` exactly once (the transition limit fires first, the
   launch path never launches past budget); and a launch-path
   budget refusal on a row under the fix-round limit applies the
   same `stuck` move in the same pass. No new GitHub
   calls.
5. Merge step: the in-process `merge.run_merge` call under the
   per-repo lock with the approved head pinned, and the `done`
   move with claim release. Tests with a fake forge: lock race
   resolves to 2 with the stage kept, pending checks in `merging`
   derive no event with the stage kept, moved head refuses into
   `stuck` with the cause journaled, failed precondition refuses
   into `stuck`, green merges and releases. The doc 19 `pr-merge`
   call price per merge.
6. Triage intake: the triage record shape, the per-issue triage
   launch for `needs-triage` rows, the loop-applied labels
   through the outbox, the one new `Tracker.create_issue` method
   with the splits applied-set (`drive-splits-filed.json`, the
   set decides, the source-and-ordinal marker line is audit and
   rebuild) and the `question` path to `needs-decision`. Tests
   with fake tracker and launch seams: verdict applied, splits
   filed once per (source issue, ordinal) with no double-file on
   retry between create and set-write (the listing marker check
   runs before every create and backfills the set), question
   blocks. Label writes ride the outbox batch; one create per
   split.
7. Design stage: the `needs_design` stage, the `design due`
   derivation with the one design round ordered as
   `request_design`, and the handoff to the existing decision
   flow. Tests with plain data and fake launch and tracker seams:
   a `needs_design` row with no round in flight launches exactly
   one design round, no launch while a round is in flight or a
   design is recorded, no design round outside `needs_design`,
   design-first never starts worker work, a recorded design
   applies `needs-decision` once with no re-apply while the
   design is unchanged, decision clearance
   advances to `working`. No new GitHub calls.
8. Migration: per-duty proofs from the section 6 table observed on
   one host, then the daemon retires there. No code; the proof is
   journal and snapshot rows.

## Options:

1. Loop-owned stages with one pure transition, rules as above
   (recommended)
2. Derived-only stages (no stored field; recompute from
   claim, record and pulls every pass)
3. Loop sends back and merges, but lows stay a hand step
4. Loop sends back, merges and files lows, but triage stays a
   hand step
5. Do nothing: the coordinator keeps the mechanical work
