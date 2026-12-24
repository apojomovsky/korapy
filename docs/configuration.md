# Configuration

Every setting korapy reads lives in one registry
(`src/korapy/settings.py`), and the table at the bottom of this file is
generated from it. If a value below disagrees with `korapy config show`,
the command wins: regenerate the table with
`uv run --locked python scripts/gen_settings_table.py` and the drift
shows up as a diff.

## Layers

Later layers win. `korapy config show --origin` names the layer each
value came from and marks values clamped by a host limit.

1. Built-in defaults, from the registry table below.
2. The host config, `<config>/config.toml` (`~/.config/korapy/` by
   default; `korapy paths config` prints the live path).
3. The ops root's `korapy.toml`: its shared tables first, then the
   `[[repo]]` entry named for the repository being resolved.
4. `KORAPY_*` environment variables: `KORAPY_` plus the key in upper
   case with dots as underscores (`agents.cap` is `KORAPY_AGENTS_CAP`).
5. CLI flags.

The host config's `[limits]` table sets ceilings on numeric settings. A
value above its ceiling is clamped whatever layer set it, and
`config show --origin` and `doctor` report the clamp. The old
`agents.runtime` key was replaced by profiles and is refused everywhere
it appears; declare a `[profiles.*]` home instead (see below).

## The project file

The ops root's `korapy.toml` holds the shared tables plus one
`[[repo]]` entry per repository. In the inline layout the ops root is
the project clone itself; in the split layout the agent side lives in a
separate ops root (`korapy init --ops PATH`) and the clone is touched
only through `core.hooksPath` and `.git/info/exclude`. A `[[repo]]`
entry sets `clone.path` (relative to the ops root) and
`clone.default_branch`, which `korapy launch` needs. A project
registers with one file per host in
`~/.config/korapy/projects.d/<name>.toml`, naming its `unit_prefix`,
its ops `root`, its guaranteed `floor` of slots and its `ceiling` of
slots; the `[resources]` share beside them is described under Host
budget below. Change the shares with `korapy projects share` rather
than editing weights by hand: the set rewrites each named registration
file, keeping every setting but dropping hand-written comments. The full
onboarding flow is in [`guide.md`](guide.md)
and [`01-onboarding.md`](01-onboarding.md).

## The accounts file

Every project on the host shares one pool, beside the host config in
`accounts.toml`. It names providers and the quota reader that knows
each provider's quota format. The reader is the only
provider-specific code, and it lives in the project's own directories,
never in korapy (korapy ships none). Each `reader_path` entry must be
absolute after `~` and environment expansion; with no file, the pool
is empty. Readers are trusted code loaded in process, so install only
readers you trust. Details: [`02-accounts-quota.md`](02-accounts-quota.md)
and the First run section of [`guide.md`](guide.md).

## Profiles

A project's default profile declares its runtime and model chains in
the same `korapy.toml`. Each chain entry names a provider from the
pool as `provider/model`; an unknown provider is a configuration
error (exit 4), and an id starting with `-` is refused. There is no
shipped default profile: a launch that resolves no declared or selected
profile fails fast with exit 4 naming the `[profiles.default]` table to
declare, instead of running a setup nobody chose. The per-launch
overlay drops exhausted providers from each chain, so a launch routes
around quota that is gone; when a required role has no live provider
left, the launch is refused with exit 75. Resolution, roles, overrides
and pinning are in [`10-agent-profiles.md`](10-agent-profiles.md).

## Board mapping

A `[[repo]]` entry whose project coordinates through hosted board
fields sets `tracker.variant = "board"` (default `"labels"`) and maps
its board in a `[repo.board]` table: the board owner plus the board
number (or node id), the korapy-owned text fields, the people-owned
columns, and a `priority_map` of board option ids to ranks. A variant
outside `"labels"` and `"board"` is a configuration error naming the
repo and the key, as are unknown concept keys; the option ids are
opaque and display names are comments only. Details:
[`07-board-fields.md`](07-board-fields.md) and
[`11-board-standard.md`](11-board-standard.md).

`board.ready` is the dispatch label, read project-wide from the
top-level `[board]` table: when it names a label, the ready-made
policy selects only tickets carrying that label; when it is empty
(the default for existing projects) every startable ticket selects as
before. `korapy init` writes `ready = "ready"` for new projects. A
custom policy that declares `ready` receives the same value, while one
that does not keeps selecting as before. Set it at the top level, not
in a `[[repo]]` entry: a per-entry value does not gate dispatch, and a
per-entry `[repo.board]` table collides with the mapping table setup
appends there.

## Host budget

With no `[resources.host]` table nothing is enforced: launches set no
slice or limit properties, and `doctor` warns that host limits are
unset while more than one project is registered (with one or no
project registered it stays ok). Once the table is set, every launch
is charged by its role and
the kernel enforces the limits through nested slices (`korapy.slice`,
then `korapy-<project>.slice`) with the agent unit under them. The
host table needs all three dimensions; a missing dimension in a role
table reads as zero. A role with no charge table runs at a built-in
default (worker 1000 cpu_m, 2048 MB, 100 pids; reviewer, research,
triage and coordinator 500 cpu_m, 1024 MB, 50 pids) so the launch still starts, and
the verdict reason and `korapy doctor` both name the default: price
the role for real from the measured usage below. A weight of zero
keeps only the floors; floors summing above
the host budget, a missing required cgroup controller, and a corrupt
host ledger are all configuration errors. Changed limits reconcile on
the next launch of that project. Clearing the budget applies nothing:
stale limits stay until the operator stops the slice by hand.

A project's share is a guarantee, not a ceiling. When the other
registered projects have no startable candidate in the pass, the
project may use their unused share, up to its own ceiling and the
host budget; the floors stay protected because a borrowed slot is
never taken from a project with a startable candidate. No hand tuning
is needed to fill the fleet: the pass lends idle share on its own
while each project's weight still splits the remainder the same way.

`korapy doctor` carries a `resources-usage` row showing each role's
configured price against the observed average and peak per agent unit
over the last day, read from the units' accounting with no new
daemon, so prices are set from data.
`[resources.pressure]` sets the saturation line for load korapy does
not control: past it, new launches refuse with exit 75 even with
shares free, while running agents are never paused or killed. An
outside fleet declares its own load with one JSON file per claim
(`<name>.json`; other names are ignored) in the `foreign-claims.d/`
directory beside the host ledger; claims subtract from the pool and
expire after the `resources.gone_s` interval below. Details:
[`09-host-resource-governance.md`](09-host-resource-governance.md).

The reserve for in-flight work holds back `admission.reserve_for_resumes`
slots, plus their matching memory, from fresh starts. A fresh `start` or
`research` is refused once the used slot count reaches the total minus
the reserve, and a fresh launch is refused while the pool cannot still
fit its cost plus the holdback, even for a project below its floor:
the reserve is never a fresh slot. The same slice holds inside each
project's share: a fresh launch is refused while its occupied share
cannot still fit its cost plus the holdback, while a resume, fix or
review may use the reserved slice, up to the reserve past the share
cap, so a freed slot goes to finishing work before the next fresh
start. An empty share always admits a fitting fresh start, so the
default of `1` stays usable on a small host. Resumes, fixes and reviews
may use it, and the pass orders them before fresh starts (see the
dispatch loop). Past a truly full total the floor rule still admits a
below-floor project: there the floor is fairness, not the reserve.
With the reserve at `0` both gates admit like before. A share refusal
names the tickets and roles holding the share, so the operator sees
what filled it without reading state files. A refused resume reads as
a capacity skip (exit 75 at the launch seam, the `reserve` or
`total-full` code in `drive --plan --json`), never as a ticket failure.

## Test lane and load

Suites run through one shared test lane instead of on top of each
other: `korapy lane run --name tests -- CMD` takes one of
`lanes.tests` slots (default 3, lock files under `<state>/lanes/`,
released on exit) and runs the command, waiting in a queue otherwise;
a wait past `lanes.wait_s` exits 75. `make check` and `make
pre-pr-check` run their test phases through the lane, and one green
proof per tree (the pinned interpreter locally, the matrix with
`MATRIX=1` in CI) is written once and reused by the takeoff, the gate
and the ship. The drive pass refuses fresh starts while the one-minute
load per cpu sits above `admission.max_load_factor` (default `1.2`),
and past `admission.max_unknown_passes` (default `3`) consecutive
passes with unreadable load, so a dead sensor fails closed instead
of wedging the fleet open; a shorter blind run stays fail-open. The
`load` skip reads like any other refusal in `drive --plan` and
the pass summary. The launch re-check enforces caps without
re-reading load. Each distinct `--name` leaves its own lock files
under `<state>/lanes/`: only the journal trims old rows, so ad-hoc
names litter the state dir.
`korapy doctor` carries a `test-lane` row saying whether the host can
carry a higher agent count. It also warns when a live agent unit's
launch environment lacks the lane switch, since that unit's suites
run outside the lane.

The lane is opt-in: a command queues on the lane only when the lane
switch is set (`LANE=1`, or `KORAPY_LANE=1` in the environment).
Only the value `1` opts in, so `LANE=0` forces no lane; the make
variable wins over the environment. The default is no lane: a
person's command runs at once, with no queue, no wait limit and no
timeout. Every agent unit's environment exports `KORAPY_LANE=1`
(beside the `KORAPY_AGENT=1` marker with `KORAPY_PROJECT`, the
registered project name else the unit prefix, and `KORAPY_TICKET`,
`repo#number`), so agent runs queue while anything else runs at once:
a person's shell, a coordinator shell outside a unit, or a stray
direct `korapy lane run`, which prints one line saying it skipped
the lane instead of queueing silently. This covers `make test`, `make
test-pinned`, `make test-matrix`, `make tui`, `make tui-check` and the
suite phase of `make pre-pr-check` (`TEST=1`).

Every agent unit's environment also exports `KORAPY_STARTED_BY`
(`loop`, `coordinator` or `hand`, from the launch's `--started-by`),
so the agent's hooks can tell a loop start from a hand start without
reading the registry; the same value is recorded in the registry entry
and sent in the snapshot's agent rows as `started_by`.

### Ship gate

The takeoff ritual (`make pre-pr-check TEST=1`,
`scripts/pre_pr_check.py`) is the ship gate: the loop runs the full
local suite on a host that runs agents at the same time, so under load
the suite can fail on timing. A failed run reruns only the failed
tests once (parsed from the unittest `FAIL:`/`ERROR:` lines, through
the same lane wrap) before it counts the failure, unless
`ship.rerun_failed_tests` (default `True`) is false. A rerun that still
fails saves the suite log under `<cache>/ship-logs/` and records the
give-up per ticket branch with the failed tests and the log path,
while a green ship clears the branch record. The tmux smoke tests in
`tests/test_tui_smoke.py` wait on bounds scaled by the measured load
average, so slow panes do not fail the gate at once. A gave-up ship
shows in snapshot `attention` as one `ship_gave_up` row per branch,
with its ticket, failed tests, log path, age and retry verdict
(`retry_due`, through `shipgate.retry_due`); the coordinator brief
lists gave-up ships too, so a loop reading the brief retries the row
past `ship.cooldown_s` (default `1800` seconds) once load per cpu sits
below `admission.max_load_factor` (default `1.2`), and unknown load
never reads as due.

## Private terms

The ops root's `korapy.toml` may list private terms that must never
reach the shared side: plain strings (`terms`) and regular expressions
(`patterns`), both matched case-insensitively. korapy always adds the
ops repository's own name and path, the host name and the home
directory path. `[private]` lives in the ops root's file only: the
host config and `[[repo]]` entries cannot set it. A bad pattern is a
configuration error, and `korapy leakcheck` scans a branch's messages,
branch name, body, added lines and changed paths against the list.

## Hygiene rules

A project declares its own host hygiene rules in the ops root's
`korapy.toml` as top-level `[hygiene.<name>]` tables, one table per
rule. Each rule names the repo it belongs to and exactly one kind:
`dir` (`base` plus `path` with an `age`, `count`, `size` or `worktree`
selector), `image` (a repo-scoped `prefix` with the `unreferenced`
selector and a required `tag_script`), or `session` (`base` plus
`path` with `retention_days`). A `worktree` dir rule is
ticket-keyed: it also sets `owner = "worktree"` and a `template`
with one `{worktree}` placeholder naming one entry (for example
`build-{worktree}`), plus an optional `grace_hours` (default 1). A
matching entry is a candidate when its worktree no longer exists, or
its ticket is done with no live unit, and nothing wrote to it within
the grace; open tickets and the main clone's entry are never
candidates, and entries matching no template are skipped. Every
launch writes its probe scratch to the per-ticket scratch dir
`<cache>/<repo>/scratch/<number>` (exported as `TMPDIR`, named in
the launch overlay), so a `worktree` rule with `path`
`<repo>/scratch` and `template` `{worktree}` reclaims it by
template. An image
rule also declares the project's tag script (a relative path joins
the ops root): the caller runs `tag_script <checkout>` once per
live checkout, passing the checkout path as the first argument,
and always keeps the tags it resolves, so the image a live
checkout would start from is never a candidate. Each printed tag
is `repository:tag`
(for example `acme-dev:aa00001`, never the bare tag); an unreadable
script, or a tag line in any other form, keeps every image row. Tables are strict: an unknown key, a bad selector, a missing
tag script, a prefix that does not start with the rule's repo,
overlapping image prefixes, and overlapping dir-rule roots are all
configuration errors (exit 4) that refuse the whole load. Roots must
sit strictly below their base and never touch protected ground
(home, clones, worktree roots, state, sessions, cache, ledgers), and
roots shared across different ops roots are all skipped by the
sweep: one tree never sweeps under two owners. `korapy disk` plans
every rule and `--apply` removes the safe rows after re-verifying
each proof, never silently doing nothing (a bad rule refuses with
exit 4, and the `hygiene` doctor row fails loudly on it).
`drive reclaim` runs the same bounded sweep on demand, in order:
merged tickets' worktrees first, then ticket-keyed directories,
then images.
Details: [`15-project-hygiene.md`](15-project-hygiene.md).

## GitHub transport

The loop's GitHub reads run over one keep-alive HTTPS connection per
host instead of one `gh` subprocess per call, and repeat reads
revalidate with the stored ETag (`If-None-Match`): a 304 answer serves
the stored body and spends no REST budget. The token comes from
`gh auth token` once per pass, held in memory only, never written,
logged, or placed in an argument list. Validators live in the board
store's `etags` table, keyed by repository and request path; the
v5-to-v6 schema migration writes a backup beside the store first.
`github.transport` falls back to the `gh` subprocess runner, and
`korapy doctor` names the transport in use in its `github-transport`
row.

The shared bucket refills at `github.refill_per_min` points a minute
(default `60`): a refill slower than a pass spends reads starves the
later projects, and a value the hourly budget cannot sustain over an
hour is a configuration error. A read the provider answers without a
body (304, served from the stored validator) refunds the upfront full
cost down to `github.not_modified_cost` (default `0.1` points), so a
revalidation-heavy pass no longer drains the bucket at a point per
unchanged read; `korapy doctor` prints the bucket's cumulative charged
points against the provider-measured spend in its `github-charges`
row. Each pass divides its
`drive.rest_max_calls` read allowance between the registered
projects by `[resources]` weight, with a per-project floor and idle
projects lending their share, and syncs projects in
`drive.sync_order` (lower first, default the registration order,
starved projects first); `drive --plan` prints the order. A board
poll's GraphQL counts against its project's slice, and so does a
labels project's spend on the `gh` fallback transport, while a repo
the shared bucket refuses collapses like a spent slice even with
slice calls left, so the bucket can no longer fail one project
silently. Passes that starve the same set rotate who runs first
instead of repeating the same loser by position.
A project starved of its share on consecutive passes is recorded
under the drive dir and announced by the `read-starvation` doctor
row. The bucket itself holds one full pass plus the 30-point
agent reserve (see the bucket capacity row above); a capacity
below the pass allowance plus the reserve refuses the pass at
startup (exit 4) with the fix line, so a small bucket can no
longer starve the later steps silently. Full listings (a resync,
and the first sync of a project, which lists everything) draw the
agent class: they wait for refill instead of failing at the
reserve. A cut-short listing never advances the cursor past the
unread items: the items after the cut are read first next time.
The pass summary prints the bucket level at start and end, and
passes ended early at the bucket on consecutive runs are recorded
under the drive dir and announced by the pacer-starvation doctor
row.

## Default-branch gate

Each dispatch pass reads every driven repository with rows in the
pass's default-branch status once (the branch name, the combined
commit status and the check-runs pages: one repo-object read, one
combined-status read, and one check-runs page per 100 runs on the
head) and pauses fresh starts and auto-merge for a repository while
its default branch is red. The
head alone decides: earlier commits are never consulted, so a still
running head reads as running even when the previous commit was red.
The exact reading per case:

- red: a completed run finished non-green (`failure`, `timed_out`,
  `cancelled`, `action_required`, `startup_failure`, `stale`), the
  combined state is `failure` or `error`, or a posted status finished
  red. Red pauses fresh starts and auto-merge for that repository.
- green: every completed run finished green (`success`, `neutral`,
  `skipped`) with none still running.
- running: at least one run is still queued or in progress and none
  completed red. Running never pauses: the pass reports `default
  branch checks still running` once per repository in `drive --plan`,
  names the reading in the pass summary, and `korapy doctor` carries
  it in its `drive-branches` row, so a busy branch never freezes the
  fleet.
- unknown: no signal at all (no posted statuses and no check runs on
  the head, including a `success` combined status with neither).
  Unknown never pauses, so a repository without CI never
  freezes the fleet, and the pass reports it as `no signal on the
  default branch` in `drive --plan` while `korapy doctor` carries it
  in its `drive-branches` row until CI posts a signal.
- unreadable: the forge was unreachable or answered something
  unusable. Unreadable fails closed for fresh starts and merges and
  open for resumes.

There is no setting for this gate: red always pauses, running and
unknown never do.

## Drive settings layers

Which file layers the pass reads for each `drive.*` setting. The
generic order is under Layers above: the host config first, then the
ops root's shared tables, then the `[[repo]]` entry. Environment
variables and flags override every file layer for every key below.
The pass is the decider: where another reader resolves a wider layer
than the pass, the reader is the one that is off.

- `drive.backfill.*`: the host config, then the driven project's ops
  root, which wins. The pass resolves once per driven project and the
  driven projects must agree; `why`, `drive --plan` and `doctor` read
  the same layers through the same resolver. A `[[repo]]` entry
  setting one of these keys is a configuration error (exit 4): the
  pass never reads the repo layer there. A ticket's priority class
  resolves through one rule (`tracker.priority_class`): the board
  rank in `extra` wins when set, else a `priority:<class>` label
  wins, else a bare `low` label reads as class `low`, else the class
  is empty; `doctor` warns on a ticket carrying both a bare `low`
  and a different `priority:*` label.
- `drive.triage_release.*`: the host config, then the driven
  project's ops root, which wins. The pass resolves once per driven
  project and the driven projects must agree; `drive --plan` and
  `doctor` read the same layers through the same resolver. A
  `[[repo]]` entry setting one of these keys is a configuration
  error (exit 4): the pass never reads the repo layer there. Within
  one priority, oldest first orders by the last tracker update: the
  store carries no creation stamp, so a recently commented old ticket
  sorts behind a newer untouched one.
- Per project (host, then the project's ops root, which wins):
  `drive.sync_order`, `drive.area_prefix`,
  `drive.area_hold_until_merged`, `drive.area_fail_open`,
  `drive.area_cap`, `drive.area_caps`.
- Host only (the pass ignores an ops-root value):
  `drive.max_starts_per_day`, `drive.rest_max_calls`,
  `drive.fix_round_threshold`, `drive.pulls_max_calls`,
  `drive.no_checks_grace_s`,
  `drive.agent_host`. `drive.period` is read by `install-timer`
  from the host config; the pass never uses it.
- `board.hold_label`: the pass resolves it per `[[repo]]` entry and
  every entry driving one board repo must agree; the shared fallback
  the pass reports under before the per-entry read comes from the
  host config. `why` reads the driving project's top-level value
  and `doctor` reads the entry for its per-repo rows.

## Coordinator invariants (proposed)

Doc [`29-coordinator-wake.md`](29-coordinator-wake.md) declares the
fleet-fed invariant table and its self-heal, all PROPOSED: one
`[[coord.invariant]]` row per invariant (`name`, `grace_s`, `heal`,
`escalate_after_s`), plus `coord.notify_after_s` (default 7200
seconds), `coord.pr_idle_after_s` (default 7200 seconds),
`coord.review_wait_after_s` (default 43200 seconds),
`coord.day_cap_warn_pct` (default 80 percent),
`coord.self_heal_max_per_pass` (default 3),
`coord.self_heal_max_per_day` (default 10), and
`coord.protected_labels` (default `design`, `security`,
`public-interface`). None of these is registered yet, so the generated
table below carries none of them; the implementing tickets in doc 29
section 10 register each key and this subsection goes away when they
land. The wake's own check keys already registered
(`drive.stage_age_s`, `coord.block_age_s`, `coord.digest_every`,
`coord.agent_quiet_s`, `coord.pr_idle_s`, `coord.decision_wait_s`,
`coord.unstarted_s`, `coord.event_ack_s`) ride in the table below.
The invariants reuse existing readings already in the table
(`disk.min_free_gb`, `disk.min_free_pct`,
`drive.max_starts_per_day`, `board.hold_label`, `drive.area_prefix`),
which stay the single source for those facts.

## Settings

One row per registered setting: the key, its built-in default, and
what it means. Do not edit this table by hand.

<!-- settings-table:start -->
| Setting | Default | Meaning |
| --- | --- | --- |
| `admission.max_load_factor` | `1.2` | one-minute load per cpu above this refuses fresh starts |
| `admission.max_unknown_passes` | `3` | consecutive passes with unreadable host load before fresh starts refuse |
| `admission.repo_cap` | `0` | live plus pending agents per repo (0 means none) |
| `admission.reserve_for_resumes` | `1` | agent slots (plus their matching resource share, and the same slice inside each project's share) never given to fresh starts: resumes, fixes and reviews may use them, up to the reserve past the share cap (0 admits like before; an empty share still admits a fitting fresh start) |
| `admission.total_cap` | `4` | live plus pending agents the host admits in total |
| `agents.cap` | `1` | this project's ceiling of live agents on the host |
| `agents.max_time` | `'3h'` | wall-clock limit for one agent run, like 3h (bare is seconds) |
| `agents.reviewer_max_time` | `'3h'` | wall-clock limit for reviewer runs, like 30m; when unset it follows agents.max_time |
| `agents.unit_prefix` | `'korapy-agent-'` | prefix of transient agent unit names |
| `board.add_per_pass` | `20` | missing board issues added per repo per pass (default: 20; 0 or less adopts nothing) |
| `board.claimed_max_age_s` | `86400` | seconds a claimed card may sit with no live agent and no open pull request before it counts as stale |
| `board.drift_max_age_s` | `600` | seconds a card may stay out of step with its issue before the doctor fails the repo |
| `board.hold_label` | `'hold'` | label that holds a ticket for the maintainer |
| `board.hold_max_age_s` | `1209600` | seconds a held ticket may sit unchanged before the attention rows name it |
| `board.item_max_age_s` | `300` | seconds before a freshness-gated read re-reads a board row live |
| `board.poll_pages` | `5` | board poll page cap per pass (default: small) |
| `board.ready` | `''` | issue label dispatch requires when non-empty (empty means every issue is eligible) |
| `board.schema_max_age_s` | `3600` | seconds before the board step refreshes the cached board schema |
| `board.status_per_pass` | `20` | board Status writes per repo per pass (default: 20; 0 or less syncs nothing) |
| `checks.no_em_dash` | `True` | takeoff refuses added lines and bodies with an em-dash |
| `checks.takeoff` | `[]` | takeoff gate commands, run in order in the worktree |
| `checks.test` | `''` | the test command the agent and takeoff run |
| `checks.timeout_s` | `1800` | seconds before a takeoff command is killed |
| `clone.default_branch` | `'main'` | the default branch of the clone |
| `clone.path` | `''` | the repository's main clone (relative to the ops root) |
| `coord.agent_quiet_s` | `1800` | seconds an agent may sit with no heartbeat before the wake fires |
| `coord.block_age_s` | `3600` | seconds a quota or budget block may refuse starts before the wake fires |
| `coord.decision_wait_s` | `86400` | seconds a ticket may wait on the maintainer's decision before the wake fires |
| `coord.digest_every` | `21600` | seconds between coordinator digests when quiet (a wake even with no triggers) |
| `coord.event_ack_s` | `86400` | seconds a handled event may sit unacknowledged before the wake fires |
| `coord.pr_idle_s` | `7200` | seconds an open pull request with no live agent may sit idle before the wake fires |
| `coord.unstarted_s` | `86400` | seconds a released ticket may sit with nothing started before the wake fires |
| `disk.min_free_gb` | `5` | free gigabytes under which the disk reads low |
| `disk.min_free_pct` | `10` | free-space percent under which the disk reads low |
| `disk.session_retention_days` | `14` | days before a finished ticket's session dir is a reclaim candidate |
| `drive.agent_host` | `''` | display name for the host segment of minted agent ids (empty hashes the hostname) |
| `drive.answered_max_age_s` | `86400` | seconds an answered ticket may sit without a close or resume before it counts as needing attention |
| `drive.area_cap` | `1` | workers that may run at once in one label area (1 keeps the single lane) |
| `drive.area_caps` | `{}` | per-area worker limits by full area label, winning over drive.area_cap (for example "area:ci" = 1 while the default is 2) |
| `drive.area_fail_open` | `False` | area lock reads claim-held areas only during a pulls outage: unreadable linked pulls stop holding other tickets |
| `drive.area_hold_until_merged` | `True` | area lock holds through the merge window: an open linked pull on another ticket keeps overlapping areas locked |
| `drive.area_prefix` | `''` | label prefix naming ticket areas for the area lock (empty means off; for example "area:") |
| `drive.backfill.classes` | `'low'` | comma-separated priority classes the backfill releases (default only the low class) |
| `drive.backfill.enabled` | `False` | release held low tickets into the release room left after the pass's proceeding rows take their slots |
| `drive.backfill.max_per_day` | `20` | held tickets one UTC day releases at most (0 means no daily cap) |
| `drive.backfill.max_per_pass` | `3` | held tickets one pass releases at most (0 releases nothing) |
| `drive.backfill.min_free_slots` | `1` | release room a project needs under its ceiling and the host cap before the backfill releases (free slots minus the pass's proceeding rows) |
| `drive.backfill.require_green_default_branch` | `True` | release only when the ticket's default branch reads green |
| `drive.dashboard_api_alert_after_s` | `300` | seconds the dashboard API may stay down before the loop prints one ALERT line (and one recovery line when it answers again) |
| `drive.fix_round_threshold` | `'normal'` | lowest review finding severity that still opens a fix round (high, normal or low): an approving review below it is merge-ready |
| `drive.max_starts_per_day` | `50` | fresh starts one dispatch pass may launch per calendar day (0 means no cap; only start and research launches count, never a resume, fix, review or restart; plans never count; the quota gate and the host budget are the real brakes) |
| `drive.no_checks_grace_s` | `1200` | seconds a pull request with no check runs at all waits before the loop resumes its worker to merge the base branch (0 disables the repair) |
| `drive.period` | `'5min'` | systemd timespan the installed timer waits after one pass ends before it starts the next |
| `drive.pulls_max_calls` | `20` | max GitHub calls one pass spends listing open pulls plus recently updated closed pulls (tickets past the cap fail closed; the no-checks repair shares what the listing leaves) |
| `drive.refused_backoff_max_s` | `900` | max seconds a refused resume or launch waits before retrying (0 disables the backoff; a freed slot or a new reason resets it) |
| `drive.rest_max_calls` | `300` | max REST calls one pass spends through its trackers (loop reads and writes; agent and forge-action calls draw the reserved share instead; the rest carries to the next pass) |
| `drive.stage_age_s` | `86400` | seconds a ticket may sit in a waiting stage with no advance before it counts as stalled |
| `drive.sync_order` | `0` | this project's position in the pass's sync order (lower syncs first; ties and the default 0 keep the registration order) |
| `drive.triage_release.below` | `3` | release while fewer than this many live agents run (the fleet-is-idle line) |
| `drive.triage_release.enabled` | `False` | release needs-triage tickets into spare agent capacity without a hand release |
| `drive.triage_release.max_per_day` | `10` | needs-triage tickets one UTC day releases at most (0 means no daily cap) |
| `drive.triage_release.max_per_pass` | `2` | needs-triage tickets one pass releases at most (0 releases nothing) |
| `drive.triage_release.milestones` | `''` | comma-separated milestone titles the release restricts itself to (empty releases any milestone) |
| `drive.worker_resume_backoff_s` | `600` | seconds a failed worker waits between resumes (a resume inside the window waits for its next try instead) |
| `drive.worker_resume_max` | `3` | max resumes of one failed worker run (a run that ends failed or timed out) before the loop holds the ticket for the maintainer |
| `eligibility.milestone_first` | `False` | order one project's start requests by milestone first (earliest due date, then version title, unmilestoned and closed-milestone last) instead of by priority alone |
| `freeze.max_age_s` | `86400` | age in seconds after which a standing freeze warns in doctor instead of silently blocking starts |
| `git.branch` | `'{type}/{issue}-{slug}'` | branch name template |
| `git.commits.conventional` | `True` | enforce Conventional Commits |
| `git.worktrees` | `'.worktrees/'` | worktree root, relative to the clone |
| `github.bucket_capacity` | `330` | points the shared GitHub bucket holds (at least one pass's drive.rest_max_calls plus the agent reserve; smaller fails the pass at the reserve, so the pass refuses to start instead) |
| `github.not_modified_cost` | `0.1` | points a not-modified (304) read charges (a conditional read the provider answers without a body refunds the full read cost down to this amount; at most one full REST read) |
| `github.refill_per_min` | `60` | points a minute the shared GitHub bucket refills (the bucket rate the pass's read allowance spends against; more than the hourly budget sustains over an hour is a configuration error) |
| `github.retry_max_wait_s` | `1800` | seconds a GitHub call may wait out a rate limit for its reset before giving up (exit 3) |
| `github.transport` | `'http'` | GitHub API transport for the loop's read paths: stdlib HTTPS or the gh subprocess |
| `hub.heartbeat_s` | `30` | seconds between hub heartbeats |
| `hub.host_id` | `''` | this host's operator-assigned hub id (empty means unregistered, hub mode refused) |
| `hub.lease_ttl_s` | `1260` | seconds a hub claim grant stays valid |
| `hub.stale_after_s` | `90` | seconds after the last heartbeat a host reads stale on the merged dashboard |
| `hub.url` | `''` | address of the hub, for example http://host-1:8000 (empty means single-host) |
| `lanes.tests` | `3` | test-lane slots: commands queued per lane lock under the state dir |
| `lanes.wait_s` | `1800.0` | seconds a lane wait holds before the waiter exits 75 |
| `merge.auto` | `False` | the drive pass merges a pull request that meets every readiness criterion; false only reports readiness, never merges (opt in per project by setting merge.auto = true) |
| `merge.method` | `'squash'` | how korapy merge lands a PR: a squash, or a merge commit |
| `merge.refusal_max_age_s` | `3600` | seconds a refused PR waits before snapshot attention names it |
| `pause.max_age_s` | `86400` | age in seconds after which a standing pause warns in doctor instead of silently blocking dispatch |
| `prompts.coordinator` | `''` | override file for the coordinator prompt (relative to the ops root) |
| `prompts.research` | `''` | override file for the research prompt (relative to the ops root) |
| `prompts.reviewer` | `''` | override file for the reviewer prompt (relative to the ops root) |
| `prompts.triage` | `''` | override file for the triage prompt (relative to the ops root) |
| `prompts.worker` | `''` | override file for the worker prompt (relative to the ops root) |
| `quota.low_pct` | `90` | usage percent at which a provider reads low |
| `quota.refresh_after_s` | `900` | explicit refresh age for quota readings; when unset the pass refreshes at half the strictest stale bound |
| `quota.unknown_blocks` | `False` | an unknown provider blocks its roles instead of passing them |
| `reclaim.every_s` | `21600` | seconds between automatic hygiene reclaim sweeps (0 sweeps every pass; a pass still reclaims right after a ticket ends) |
| `reclaim.max_paths` | `25` | hygiene paths one pass reclaims at most (0 disables the sweep) |
| `registry.count_toward_cap` | `True` | live registered ticket workers take cap slots |
| `registry.gone_s` | `3600` | seconds without a heartbeat before an agent is dropped |
| `registry.stale_s` | `600` | seconds without a heartbeat before an idle agent reads stale (a live unit busy with a command reads live) |
| `resources.gone_s` | `600` | seconds a foreign claim counts against the pool |
| `review.budget.base_minutes` | `15` | reviewer minutes before the diff size matters (loading, build, fast gates) |
| `review.budget.ceiling_minutes` | `120` | agent runtime ceiling in minutes for one dispatched reviewer |
| `review.budget.floor_minutes` | `30` | hard limit floor in minutes, however small the diff |
| `review.budget.limit_multiple` | `3` | hard limit as a multiple of the expected duration |
| `review.budget.seconds_per_line` | `6` | reviewer seconds per changed line in the diff |
| `review.required` | `True` | takeoff needs an approving review record for the head |
| `serve.bind` | `'127.0.0.1'` | address to bind (default 127.0.0.1, loopback) |
| `serve.max_streams` | `20` | concurrent stream connections before the server sheds with 503 |
| `serve.origins` | `[]` | dashboard origins allowed cross-origin (exact match, never *) |
| `serve.port` | `8420` | port to bind (default 8420, a fixed unprivileged port with no common clash; 0 picks a free port for a second or throwaway instance) |
| `serve.snapshot_ttl_s` | `2` | seconds between background snapshot rebuilds; every request serves the last good build instantly and says how old it is |
| `serve.tail_max` | `200` | maximum activity lines one tail read returns |
| `ship.cooldown_s` | `1800` | seconds a gave-up ship waits before the loop retries it |
| `ship.rerun_failed_tests` | `True` | rerun only the failed tests once before counting a ship failure |
| `starvation.passes` | `3` | consecutive pressuring passes before the watchdog calls the fleet starved (a pass pressures while startable work waits and the live count stays below the smaller of the cap and the waiting count) |
| `starvation.renotify` | `7200` | seconds between starvation notifications while one episode stays active |
| `sync.audit_per_pass` | `5` | rolling audit rows re-read per repo per pass (default: 5; 0 or less disables the rolling audit) |
| `tracker.operators` | `[]` | tracker logins treated as operators (default: the repository owner only) |
| `tracker.repo` | `''` | tracker repository as owner/name (default: the clone's origin) |
| `tracker.variant` | `'labels'` | tracker source: labels or board (default: labels) |
<!-- settings-table:end -->
