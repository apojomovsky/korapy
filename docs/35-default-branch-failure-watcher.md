# 35: a watcher that files a ticket when the default branch has a failing job

Status: design, awaiting maintainer approval (no product code ships with this doc).

Nothing in the loop reacts to a red default branch. `korapy drive`
refuses fresh starts while the branch is red and the pull-request
pipeline only handles pull requests, so a red default branch waits
until the maintainer looks. This design settles how a watcher notices
a failing job on the default branch and gets it a ticket.

A related gap: a failing job inside a workflow run that is still in
progress is easy to miss, because the run has no conclusion until
every job has finished. A check that reads only the run's conclusion
reports such a run as pending while one of its jobs has already
failed.

Conventions: module, function and file names quoted below were read
from the tree at design time (`drive.py` with `branch_green_refusal`
and `BRANCH_RUNNING`, `forge.py` with `default_branch_green` and
`RUNNING`, `github/forge.py` with `_check_runs_green`,
`_branch_runs_green` and `_status_red`, `tracker.py` with the
`Tracker` protocol, `settings.py` with its registry, `docs/ticketing.md`
with R1-R6). Behaviour not yet implemented is marked PROPOSED;
everything else describes the tree as it stands. Stand-ins below use
`example/demo` for the repository: no person, host or account appears.

The five ticket questions map to sections: detection is section 1,
the filing action is section 2, ownership is section 3, flakes are
section 4, and the settings are section 5. Section 6 lists the decisions
for the maintainer, section 7 the verbs and exit codes, and section 8
the implementing tickets in order.

## 0. Scope and non-goals

PROPOSED: the failing-job signal on the default-branch head
(section 1), the file-or-comment action with its dedupe key
(section 2), where the watcher runs and how a project opts in
(section 3), the rerun story (section 4), and the settings that
carry it (section 5).

Non-goals: changing what `default_branch_green` means or what the
gate does with it (the refusal stands as is); a second branch-health
reader (one fact, one place); a second ticket-filing path beside the
tracker (section 2 extends the interface, never around it); changing
what a review record means or who writes it; judgment calls (a ticket
that needs the maintainer's decision still goes through the decision
flow); touching the coordinator lease, journal or event queue.

## 1. Detection: read the check runs, red is red even beside running

Today `forge.default_branch_green` (`forge.py`) already sees an early
job failure. Its GitHub adapter (`github/forge.py`,
`_branch_runs_green`) pages the head's check-runs listing to a short
page and `_check_runs_green` returns False on the first completed run
with a non-green conclusion, even beside runs still in flight; paging
keeps reading past running pages so a red run on a later page still
reads red. `RUNNING` means runs all still in flight with no completed
red: unknown, never red. `drive.branch_green_refusal` (`drive.py`)
refuses fresh starts only on False and lets `BRANCH_RUNNING` through,
reporting it once per repository as still running.

So no fix is needed to the gate: an early job failure on the default
branch already refuses fresh starts. The gap is granularity, not
verdict. The gate returns one boolean per repository; the watcher
needs to name WHICH jobs failed, on WHICH head, with links to the run
and the failing step, so the ticket is actionable and deduplicable.
That enumeration does not exist yet: nothing outside the two adapters
reads per-job identity.

Options:

1. Reuse the check-runs listing, return one entry per check with its
   conclusion (recommended). The head's check runs already carry
   per-job identity for the common case: one entry per job with its
   name, conclusion and a details URL. PROPOSED: one new forge
   method beside `default_branch_green`, for example
   `branch_checks(repo) -> tuple[BranchCheck, ...]`, where each item
   carries the head SHA, the workflow (or app) name, the check name,
   the conclusion, the run URL, the run id, and the ordering fields
   (`completed_at`, id), plus a completeness flag in the
   `pulls_index.complete` shape: the listing is complete only when
   every page was read inside the page bound. The enumeration
   dedupes by (workflow/app, check name) with the latest entry per
   key winning: the entry with the greatest `completed_at` wins,
   breaking ties by the greater id, so page order never decides.
   A null `completed_at` (the provider leaves it null until the run
   completes) sorts below any timestamp, and null against null breaks
   by the greater id: a running entry never wins over a completed
   entry under the same key. A
   passed rerun beside its older failed attempt under one key reads
   green for that key, a still-red key reads red, and two workflows
   emitting the same job name never collapse to one key. Red keys
   drive filing (section 2) and green keys drive closes (section 4),
   which is why the enumeration carries conclusions instead of
   returning failed entries only: with a failed-only listing, "key
   absent" cannot tell a renamed check from a green one, and under a
   truncated listing it cannot tell "now green" from "page never
   read". The GitHub adapter derives it from the same listing the
   gate already reads (section 3 explains the paging cost);
   everything else takes the plain data. No new API shape leaves the
   adapter, and the gate's reading stays the single verdict.
2. Read workflow runs plus their jobs. Richer (per-step detail,
   rerun-of semantics, attempt numbers) but a second listing behind
   the forge with its own paging, its own rate cost, and provider
   shapes the check-runs path already abstracts.
3. Read only run conclusions. Cheapest, but repeats the exact gap the
   ticket names: a run still in progress reports pending while one of
   its jobs has already failed. Rejected.

Decision: option 1. Document that `branch_green_refusal` already sees
early failures; the watcher adds enumeration, not a new verdict.

The per-step link (the failing step inside the job) is best effort:
when the check run's output summary names it, carry it; otherwise
link the run and let the worker read the log. The design does not
require step parsing to file.

## 2. Action: at most one ticket per failing job and head

For each failing job, PROPOSED: file at most one `priority:high`
ticket per job and head, linking the run and the failing step, or
comment on the open one. Never file a second ticket for the same
failure.

The dedupe key is `(repo, head SHA, workflow/app, check name)`.
A rerun under the same head keeps the key; a new head starts a new
episode (section 4). The watcher derives the key from the forge data,
then looks for an open ticket carrying it before filing.

Options:

1. Machine-readable footer marker in the ticket body (recommended).
   The filed body ends with a fixed footer line, for example
   `Branch-watch: <repo> | <head-sha> | <workflow/app> | <check-name>`,
   plus the run URL and the failing-step line in the body. Fields are
   separated by a vertical bar with backslash escaping (a literal
   backslash or bar inside a field is backslash-escaped), so check
   names with spaces and slashes round-trip; a naive split on spaces
   is never the parser. The watcher finds the open ticket by scanning
   open tickets for the marker (through the tracker listing the pass
   already holds, never a new query per key), comments only on new
   evidence (a run id not yet recorded on the ticket) when still
   failing, and files only when no open ticket carries the key. The
   listing carries bodies but no comments, so the recorded run ids
   come from one `Tracker.comments` read per open watcher ticket per
   pass (oldest first, counted in the shared budget in section 3):
   an evidence comment carries its run id, and a run id already
   present in the body or in those comment bodies comments nothing.
   The marker is one format in one place, beside the render helper,
   with one render and one parse that T1 pins against spaced names.
2. Labels as the key. A label per failure does not scale: label
   names would carry SHAs and job names, polluting the shared label
   vocabulary and the board.
3. Store-only state. The board store already tracks coordination
   writes, but the store is a cache that can be rebuilt; a rebuilt
   store would refile duplicates. The tracker body stays the durable
   record, so the marker lives there.

Decision: option 1. The body the watcher files obeys the ticketing
rules (`docs/ticketing.md`) like any hand-filed ticket: it calls the
person the maintainer (R6), carries acceptance criteria (R4), names a
`bug` or `enhancement` type label plus a `priority:high` label with a
milestone so it is pickable (R5), links
the run with a plain URL rather than a bare `#N` (R2), and states no
fake dependency (R3). The lint row (`ticket lint`) covers these bodies
unchanged, and T2 requires a clean R1-R6 lint on the filed body. Filing goes through the tracker, never around it: the
`Tracker` protocol has no create method today, so PROPOSED is one new
method, for example
`file(repo, title, body, labels, milestone) -> number`,
where `milestone` is `int | None`, the provider milestone number
(or None for no milestone), implemented once in the GitHub adapter
(the only place that knows provider shapes) and faked in tests. The
`labels` parameter carries the R5 labels at filing time (the type
label plus `priority:high`), and `milestone` carries the R5
milestone, so filing never goes through `add_label`, which stays
refused for non-loop-owned names, and never through `write`, which
covers only `agent` and `status`. When the project configures
`drive.watch_milestone` (section 5), the adapter resolves the title
to the provider number at filing time; that resolving read counts
against the same pass budget (section 3). When the title is empty or
names no provider milestone, the file is skipped fail-closed and
named in `--plan`:
the section never files without the R5 milestone, and never files
an unmilestoned ticket one implementer would lint-clean while
another rejects. Nothing outside the adapters
calls `gh` or knows issue URL shapes. Closing needs the same
treatment: the protocol has no close method, so PROPOSED is one new
method beside `file`, for example `close(repo, number)`, implemented
once in the adapter. The rerun story (section 4) also widens
`comment`'s contract: today it posts for the decision protocol only
("nothing else posts comments"), and the watcher's evidence comments
become the second sanctioned caller, decided in the implementing
ticket.

A filing pass never files twice for one key even when the listing
repeats it: the check-then-file runs under the pass's single-instance
lock (section 3), and the marker scan plus file is one serialized
critical section per key. That at-most-once guarantee is scoped to one
pass on one host: two hosts driving the same repository could race,
and the design accepts that race (the marker scan makes the window one
duplicate at most, and the second ticket reads as a duplicate of the
first) rather than adding cross-host locking, so the ticket's "never
a second ticket" reads per host, not across hosts.

## 3. Ownership: part of the drive pass, opt in per project

Options:

1. Part of `korapy drive`, behind a setting (recommended). The drive
   pass already pays the reads the watcher needs: one repo-object
   read, one combined-status read and the check-runs pages per driven
   repository per pass, plus the single-instance lock and the per-pass
   GitHub budget the pacing layer accounts. The watcher reuses the
   pages the gate already read through one shared page-reader defined
   in T1, then continues paging under the same `drive.rest_max_calls`
   budget to enumerate the remaining failed entries: the gate
   short-circuits on the first red page, so a red head always costs
   the continuation pages, and T3 bounds total pages per head instead
   of promising zero extra reads. The watcher reads the open-ticket
   markers only from the tracker listing the pass already holds
   (never a new query per key); the only per-ticket tracker reads are
   the `Tracker.comments` calls from section 2 (at most one per open
   watcher ticket per pass), and those reads plus the milestone
   title-resolution reads, files and comments all spend under the
   pass's existing `drive.rest_max_calls` budget with no new budget
   line. Watcher writes are additionally capped per
   pass (PROPOSED setting in section 5, mirroring `pulls_max_calls`,
   with unfiled keys carried to the next pass), so a mass-red matrix
   head cannot spend the shared allowance and push later repos into
   `budget_skipped`. It inherits the lock, the pacing and the
   `--plan` surface for free. A project opts in through the setting
   (section 5); opted out, the pass behaves as today. The section
   runs only for repos whose sync completed this pass: a repo whose
   sync was skipped or is stale (spent REST budget, the
   `budget_skipped` set) is skipped that pass, named in `--plan`, so
   a stale store never files a same-host duplicate from a marker scan
   that missed the open ticket.
2. A separate timer and verb. Its own schedule and lock, its own
   budget lines, and a second reader of the same head: two resolvers
   for one fact, which the repository's rules call a bug even when
   the two agree today.
3. A hook for the project's pipeline. Splits ownership of a
   mechanical step across every project, and each project re-solves
   dedupe, pacing and the filing path.

Decision: option 1. The watcher is a drive-pass section that runs
after the branch-health reads, only for opted-in repositories, and
`--plan` previews what it would file or comment on without writing
anything, like every other drive preview. PROPOSED scope: only repos
whose tracker variant is `labels`. A board-variant repo is skipped by
the section (fail closed, named in `--plan`); a board-side `file`
is out of scope for the first implementation tickets, which cover
the GitHub adapter path only.

## 4. Flakes: a passing rerun closes the ticket with its evidence

When a rerun of the failed job passes, the ticket must not linger as
actionable. At the same time a close must prove what passed: closing
on a newer head's green while the old head's job never reran would
claim a rerun that never happened.

Options:

1. Comment the rerun evidence and close, keyed on the same head (recommended).
   When the watcher's next read for an open marker key shows the same
   head SHA with that (workflow/app, check name) key now green (a
   rerun passed on the same head), it comments the passing run link
   on the ticket and closes it as a flake-or-fixed, recording the
   rerun. A still-red head comments only on new evidence: a run id
   not yet recorded in the ticket body or its `Tracker.comments`
   bodies (section 2); a repeated listing of the same run id comments
   nothing, so a head red all weekend never drowns the ticket.
   A close never depends on its evidence comment posting first: the
   section closes whenever the key reads green and the ticket is open,
   and comments only on a new run id, so a pass where the comment
   posts but the close fails (rate limit, crash) retries the close on
   the next pass without re-commenting. Closes need proof, so they
   need a complete listing: when the enumeration hit the page bound
   (`complete` false), the section still files and comments on the red
   keys it saw but closes nothing that pass, the same fail-closed
   shape as `pulls_index.complete`, so a truncated listing never reads
   an unread page as "now green". When the head moves on, the section
   enumerates the repo's open watcher markers from the pass-held
   listing and checks each open key against the new head's
   enumeration: when the same (workflow/app, check name) key is
   present and green on the new head, it comments
   that the head moved past the failure and closes it as superseded,
   naming both SHAs. When the key has no entry on the new head (the
   check was renamed or removed), it comments that the check has no
   referent on the new head and closes as superseded-unknown, naming
   both SHAs and never claiming the old job passed. Either way the
   evidence lands on the ticket before the close, so the record shows
   what was proven.
2. Comment only, never close. Leaves stale high-priority tickets open
   after every flake; the maintainer triages what the watcher could
   have closed with proof in hand.
3. Close silently. Destroys the evidence the ticket existed for and
   hides flake frequency the project may want to see.

Decision: option 1. A ticket the watcher closed carries its full
history: the failing run, the failing step, and the passing rerun or
the superseding head. Flake counting across episodes is explicitly
out of scope for the first implementation tickets (section 8); the
closed tickets with their markers are the data a later aggregation
reads.

## 5. Where the settings live: one helper, exit codes unchanged

PROPOSED: the watcher adds three keys to the existing settings
registry beside the other `drive.*` keys: the opt-in (for example
`drive.watch_red_branch`, a boolean defaulting to False), a per-pass
write cap (for example `drive.watch_max_calls`, defaulting to a small
bound, mirroring `pulls_max_calls`), and the R5 milestone title (for
example `drive.watch_milestone`, a string defaulting to empty, meaning
unconfigured), each resolved through the one `settings` helper like
every `drive.*` key, in the per-project class: the host config first,
then the driven project's ops root, which wins, like the other
per-project `drive.*` keys. A `[[repo]]` entry setting any of the
three keys is a configuration error (exit 4), as with the
`drive.backfill.*` keys. An empty `drive.watch_milestone` files
nothing: the section skips the file fail-closed and names it in
`--plan`, the same as an unknown title (section 2).
One fact, one resolver, one place: a second resolver for the same fact
is a bug. The exact key names are fixed in the implementing ticket
and documented in `docs/configuration.md` (Drive settings layers plus
the settings table) in the same PR, per the docs-freshness rule.

Options:

1. `drive.*` keys through the registry, default off (recommended)
2. an environment variable read beside the registry
3. a per-repository table naming watched repos

Decision: option 1. The registry already layers host and project
values with checks, and the drive layer already resolves every key
through it; an environment variable or a second table would be a
second resolver for one fact. The registry itself never refuses a
repo-layer value, so the watcher's own resolver implements the
`[[repo]]` refusal in the same shape as
`backfill._reject_repo_layer`: it walks the driven project's
`[[repo]]` entries, and any of the three watcher keys set with a REPO
origin raises a usage error naming the entry and the key, so a value
the per-project pass would silently ignore fails closed instead.

Exit codes are unchanged: the watcher never sets an exit by itself.
It only votes inside the existing pass decision. A filing or evidence
comment counts as pass activity only through the existing fallthrough
to 0: the implementation never increments the launch `started` count
and never appends a journal start row for watcher activity, so
`blocked and started == 0` still exits 3 when launches are
unreachable even as the watcher files, and a pass where the watcher
files or comments nothing exits exactly as the same tree with the
watcher off. In particular an
opted-in idle pass over a green branch still exits 0, as today, not 1:
green reads as nothing watched, never as work done. The watcher draws
every read and write from the existing `drive.rest_max_calls`
allowance, so it adds no new exit; when the allowance is spent the
existing `budget_skipped` rule decides the exit, exactly as with any
other section spending it. The per-pass write cap bounds that
coupling: at most the capped writes per pass, with the rest carried
to the next pass. Locks, outages and usage errors keep their existing
meanings (2, 3, 4).

## 6. Decisions for the maintainer

1. Detection granularity: enumerate one conclusion-carrying entry
   per check beside the existing green verdict (section 1,
   option 1), keyed by (workflow/app, check name) with
   greatest-`completed_at` (tie-break greater id, null below any
   timestamp) winning, plus a completeness flag, no change to
   `branch_green_refusal`.
2. Dedupe: bar-separated footer marker with
   `(repo, head SHA, workflow/app, check name)` plus file-or-comment
   through one new `Tracker` method
   `file(repo, title, body, labels, milestone)` (`milestone` is
   `int | None`, resolved in the adapter) with `close` beside it
   (section 2, option 1). At-most-once is scoped to one pass on one
   host; the cross-host duplicate race is accepted, not locked out.
   An empty or unknown milestone title skips fail-closed, named in
   `--plan`. Labels-variant repos only; board-variant repos are
   skipped.
3. Ownership: a drive-pass section behind an opt-in setting, with a
   `--plan` preview, reusing gate pages then continuing under the
   same budget (total pages bounded), recorded run ids from
   `Tracker.comments` (at most one read per open watcher ticket per
   pass, counted in the same budget), capped writes per pass with
   carryover, skipping repos whose sync was skipped or stale that
   pass (section 3, option 1).
4. Flakes: comment the rerun evidence and close, keyed on the same
   head; still-red comments only on new run ids read from the body
   and `Tracker.comments` bodies; the close stands independent of
   the comment; closes need a complete listing and a truncated
   listing closes nothing; superseded close when the head moves on,
   with the renamed-or-removed rule, each scan reading the pass-held
   listing (section 4, option 1).
5. Settings and exits: `drive.*` keys (opt-in, write cap, plus
   milestone title) through the settings registry with the `[[repo]]`
   refusal in the watcher's own resolver; the watcher only votes inside the
   existing pass decision, never touches `started` or the journal
   count, and never sets an exit by itself, so exit codes are
   unchanged (section 5).

Each decision above names its options and its recommended pick, so
no separate options block is needed.

## 7. Verbs and exit codes affected

No verb changes in this ticket (design only, no product code). When
the implementing tickets land: `korapy drive` gains the watcher
section (including its `--plan` preview lines); no new verb is
proposed. Exit codes are unaffected: the watcher adds no exit of its
own and a pass where it does nothing exits exactly as the same pass
with it off, so an opted-in idle green pass keeps today's 0
(section 5). The implementing PRs update
`docs/commands.md` for the new `--plan` lines and
`docs/configuration.md` for the new keys in the same PRs, per the
docs-freshness rule; the README is untouched (no pitch, install or
quickstart change).

## 8. Implementation tickets, in order

Each is one agent of work with its own tests: fakes behind the forge
and tracker seams, canned check-runs pages, a fake clock. No network,
no real filing. A new `Tracker.file` (or equivalent) is the only new
write path, and its tests prove at-most-once filing per key under a
repeated listing.

- T1: the pure core. The conclusion-carrying check enumeration over
  canned check-runs pages (including a red entry beside running
  entries across page boundaries), the
  `(repo, head, workflow/app, check)` key derivation with
  latest-entry-per-key wins by greatest `completed_at` (tie-break
  greater id, never page order; null sorts below any timestamp) keeping
  each key's conclusion, the completeness flag (false when the page
  bound truncates the listing), and the footer marker render and parse,
  pinned to the one shared check-runs page-reader the gate and the
  watcher both use. Acceptance: a red-beside-running page enumerates
  the red entries with red conclusions and the running entries as
  not-yet-red; a failed attempt (timestamped) beside its in-flight
  rerun (null `completed_at`) under one key still reads red for that
  key; a failed attempt beside its passed rerun under one key reads
  green for that key in either page order (reversed-order canned pages
  included); the same job name under two workflows keys separately,
  so red beside green under one name still files for the red
  workflow; a red-beside-green same-name case is covered; a listing
  cut by the page bound reports `complete` false with the red keys
  seen so far; the marker round-trips through render and parse,
  including a check name with spaces and a slash.
- T2: file-or-comment through the tracker seam. The new `Tracker`
  `file(repo, title, body, labels, milestone)` and `close` methods
  with the GitHub adapter implementations (labels variant only; a
  board-variant repo has no file path and the section skips it),
  the open-ticket marker scan, the widened `comment` contract (the
  watcher's evidence comments become the second sanctioned caller
  beside the decision protocol), and the at-most-once rule under a
  repeated listing, scoped to one pass on one host. Filing-time
  labels carry the R5 type and `priority:high` labels, never routed
  through `add_label`. An empty or unknown milestone title skips
  the file fail-closed and names it in `--plan`. Acceptance with
  fakes: first sighting files one `priority:high` ticket with
  milestone and an R1-R6-clean body; second sighting with a new run id
  comments instead and same run id comments nothing;
  an empty milestone title and an unknown milestone title each file
  nothing and name the skip; no path reaches the network except
  through the seams.
- T3: the drive-pass section with the opt-in setting and the
  `--plan` preview. Three `drive.*` keys through the settings registry
  (opt-in default off, write cap mirroring `pulls_max_calls`,
  milestone title defaulting to empty) with the `[[repo]]` refusal in
  the watcher's own resolver, in the same shape as
  `backfill._reject_repo_layer`, the section reusing the pass's
  branch-health pages through T1's shared page-reader then continuing
  under the same `drive.rest_max_calls` budget, the marker scan from
  the pass-held tracker listing with no per-key tracker query, and
  recorded run ids from `Tracker.comments` (at most one read per open
  watcher ticket per pass, counted in the same budget). Watcher
  activity never touches the launch `started` count or the journal.
  Plan lines name what would file or comment. Acceptance: opted out
  changes nothing, including the exit; opted in with a green head and
  nothing else to do exits exactly as the same pass with the watcher
  off (0 today); a `[[repo]]` entry setting any of the three watcher
  keys fails the pass with exit 4 naming the entry and the key;
  milestone title resolution reads the `drive.watch_milestone` key
  through the registry with an empty default filing nothing; opted in
  with fakes files through T2's path with total check-run page reads
  bounded and counted in the same budget, including the red-path
  continuation pages and the `comments` reads; writes stop at the
  per-pass cap with the rest carried to the next pass; a repo whose
  sync was skipped or stale that pass is skipped by the section;
  launches unreachable with a filing in the same pass still exits 3
  with `started` at 0; `--plan` writes nothing.
- T4: the rerun story. Same-head green comments the passing run and
  closes, with the close independent of the comment (close whenever
  the key reads green and the ticket is open; comment only on a new
  run id); newer-head green comments the supersede evidence and
  closes, enumerating open markers from the pass-held listing, with
  the renamed-or-removed rule (no referent means
  superseded-unknown, never a claimed rerun); a still-red head
  comments only on a new run id read from the body and
  `Tracker.comments` bodies, never twice for one run; a truncated
  listing (`complete` false) closes nothing. Acceptance:
  each transition with fakes, a repeated listing of the same run id
  (already present in the body or `comments` bodies) commenting
  nothing, the
  renamed-check case closing as superseded-unknown, a truncated
  listing closing nothing even with the key absent, a
  comment-success/close-failure pass retrying the close next pass
  without re-commenting, and no close without its evidence comment on
  the ticket.
