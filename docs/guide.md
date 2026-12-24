# Operator's guide: running korapy on one host

This guide takes you from an empty Linux host to a fleet of headless
agents driven by `korapy drive`, and shows how to coordinate that fleet
day to day. Every command below was checked against the real parsers
(`tests/test_guide.py` parses each shell block), and every sample
output was produced by the real tool in a temporary state directory.
Paths and hostnames in outputs stand for your own: where you see
`/tmp/EXAMPLE`, read the path from your own `korapy paths`.

## What korapy is

korapy is an opinionated core for running a fleet of headless coding
agents on one Linux host. It launches agents as systemd user units in
one worktree per ticket, keeps their sessions, routes their models
around exhausted quota, admits them under one host cap and budget,
paces their GitHub calls, and cleans up branches, worktrees, caches
and sessions only once it can show nothing is lost. It is not a
project manager: your project brings its own board, eligibility rules,
prompts and policies. It is Linux only, GitHub only (behind the
tracker and forge interfaces), headless runtimes only, and one major
version of each runtime at a time.

The host programs korapy needs are checked by one verb:

```sh
korapy deps
```

What you should see is one `ok` line per program, or the install
command for what is missing:

```text
ok  uv         0.13.5   runs korapy, its Python and its tools
ok  git        2.43.0   clones, worktrees and branches, one worktree per ticket
ok  make       4.3      the repository's entry points
ok  curl       8.5.0    the installers below
ok  gh         2.102.0  GitHub: issues, pull requests, boards
ok  docker     29.9.0   agent toolchains, and image pruning by the host keeper
ok  systemd    255      agents run as transient systemd --user units
ok  linger     yes      user units keep running after you log out
ok  omp        18.14.0  agent runtime (major 18 until the cutover to 19)
ok  muse       1.4.14   agent runtime (major 1 until the cutover to 2)
```

Ten programs are required. Two more are optional: `tailscale` matters
only for multi-host setups (any network that gives each host an address
works), and `mergiraf` gives syntax-aware merges through the
`merge=mergiraf` routing in `.gitattributes` (without it git falls back
to its line merge). `make bootstrap` (needs only `uv`) installs the
Python, the locked environment, the git hooks and the merge setup, then
runs this check. It never uses
sudo: for anything missing it prints the commands to run yourself and
exits 1.

Install from a checkout:

```sh
make install
```

That runs `uv tool install --reinstall .`, which puts `korapy` on your
PATH. Re-run it to upgrade.

## First run on a host

Start with the read-only health report:

```sh
korapy doctor
```

What you should see is one row per check, `ok`, `warn` (`!`) or `fail`
(`✗`), each failure naming its fix:

```text
✓ deps: 10 required programs present
✓ accounts: the accounts file is usable
✓ settings: the host config and korapy.toml resolve
✓ state-dir: the state and config dirs are writable and owner-only
✓ linger: linger is on for LOGIN
✓ user-manager: the user manager answers (0 units)
✓ drive-timer: the user timer korapy-drive.timer is enabled
✓ drive-projects: every registration loads and every policy entry resolves
✓ quota-readers: every configured reader loads
✓ registry: 0 entries (live=0, stale=0, finished=0)
✓ prompts: the role prompts are built-in or valid overrides
✓ disk: disk pressure ok
! resources: no host budget configured with 2 projects registered: the budget gate passes everything and only the count ceiling governs, so agents contend for cores
  fix: set [resources.host] in CONFIG/config.toml to enforce budgets (see docs/configuration.md Host budget), then run `korapy doctor` again
✓ resources-ledger: the host ledger reads (0 projects, 0 foreign claims)
✓ resources-marker: no ledger marker yet: the next launch records STATE
✓ resources-pressure: host pressure readings are available
✓ resources-foreign: no foreign claims
✓ profiles: no profiles declared
✓ profile-runtimes: no profile references a runtime
✗ profile-default: no profiles declared: a launch with no profile selection fails (exit 4)
  fix: declare [profiles.default] with a runtime, e.g. [profiles.default] runtime = "muse", or select a default with `korapy profile set --global NAME` or committed `profile.default`
```

`doctor` exits 0 when every row is ok or warn, 1 on a failing check,
and 3 when the user manager bus is gone. Each registered board repo
adds one `board:REPO` row. `korapy doctor --json` prints the same
report as one document. Read `✓` as healthy, `!` as usable but open
(the unset host budget above is the normal first-run warning), and
`✗` as stop and run the `fix:` line. On a host where the timer is
not installed yet, the `drive-timer` row reads warn (`not installed`)
instead of ok; it turns ok after `korapy drive install-timer` below.
The `profile-default` fail above is the normal first-run state for a
project with no declared profile yet: `korapy init` (below) writes the
`[profiles.default]` table, and the row turns ok on the next run.

Know where korapy keeps things:

```sh
korapy paths --mkdir
korapy paths state
korapy config show
```

What you should see from the first command:

```text
state = /tmp/EXAMPLE/state
config = /tmp/EXAMPLE/config
cache = /tmp/EXAMPLE/cache
sessions = /tmp/EXAMPLE/state/sessions
```

The state dir holds ledgers, the board store and logs; the config dir
holds the host config, the accounts file and the project
registrations; the cache dir holds scratch files such as PR body
drafts; sessions holds one directory per agent session.
`KORAPY_STATE`, `KORAPY_CONFIG`, `KORAPY_CACHE` and `KORAPY_SESSIONS`
move them, and must name absolute paths (a relative value is refused).
Unset, they follow the XDG base directories under `~/.local/state`,
`~/.config` and `~/.cache`. One deliberate exception: the host-wide
resource ledger ignores `KORAPY_STATE` and lives under `XDG_STATE_HOME`
alone, so every project on the host shares one pool. A marker beside
it records which state dir owns this host, and a launch from another
state dir refuses with exit 4, so two fleets never share a host
unknowingly. Move state only while no fleet runs on the host:

```sh
KORAPY_STATE=/srv/korapy/state korapy paths
```

Next, the accounts file. Every project on the host shares one pool,
in the config dir as `accounts.toml`. It names providers and the
reader that knows each provider's quota format. The reader is the only
provider-specific code, and it lives in your ops directories, never in
korapy (korapy ships none):

```toml
# ~/.config/korapy/accounts.toml
reader_path = ["~/ops-root/readers"]
[[provider]]
name = "provider-a"
reader = "my_tools.quota:ProviderA"
```

Each `reader_path` entry must be absolute after `~` and environment
expansion; korapy puts the entries on `sys.path` only while a reader
loads. Reader modules are trusted code that loads in process, so only
install readers you trust. With no file, the pool is empty:

```sh
korapy quota
korapy quota refresh
korapy quota refresh PROVIDER
korapy quota mark PROVIDER --until UNTIL --reason TEXT
korapy quota unmark PROVIDER --reason TEXT
```

What you should see from `korapy quota` before any provider exists is
one line: `no providers`. `refresh` runs the readers and records
readings or failures. `mark` blocks a provider until the given epoch
seconds (default: now plus the cooldown); `unmark` releases it early.
Every reading prints its age, and a stale one says why: `never ran`,
`reader failed`, or `too old`. A dead reader shows in `korapy quota`
and the doctor but does not stop the fleet. The dispatch pass
refreshes readings older than its refresh age (half the strictest
stale bound, or the `quota.refresh_after_s` setting when explicitly
set) by itself at the start of the pass, recording failures the same
way the verb does, so admission and the dashboard keep seeing a fresh
ledger.

Then the host budget. With no `[resources.host]` table nothing is
enforced: launches set no slice properties and the doctor warns, as in
the first-run output above. Once the table is set, every launch is
charged by its role and the kernel enforces the limits through nested
slices:

```toml
# ~/.config/korapy/config.toml
[resources.host]
cpu_m = 8000
memory_mb = 16000
pids = 4096

[resources.role.worker]
cpu_m = 1000
memory_mb = 2048
pids = 256

[resources.role.reviewer]
cpu_m = 500
memory_mb = 1024
pids = 128

[resources.role.triage]
cpu_m = 250
memory_mb = 512
pids = 64

[resources.pressure]
max_load_per_cpu = 2.0
min_mem_available_pct = 10.0
```

The host table needs all three dimensions. A role with no charge table
runs at a built-in default, named in the verdict and warned in
`korapy doctor`. An exhausted budget or share refuses
the launch with exit 75 and the numbers that refused it. Past the
`[resources.pressure]` saturation line, new launches refuse with exit
75 even with shares free; running agents are never paused or killed by
pressure. Each project's registration may add a `[resources]` share
beside its count floor and ceiling: a `weight` splitting what remains
after every floor, per-dimension floors guaranteed even past a full
pool, and optional ceilings. A project with a ceiling of 0 (a shadow
or paused project) reserves nothing: its weight and floors read as
zero in the split, so the host budget divides among the projects that
can start agents. No slice is created for it: the count gate refuses
its launches first, so no launch ever reaches the slice setup, and raising
the ceiling re-splits on the next launch. A slice left over from before
the project was paused is owed no limits (stop it by hand if `doctor`
warns). An outside fleet declares its own load
with one JSON file per claim in the `foreign-claims.d/` directory
beside the host ledger; claims expire after `resources.gone_s`
seconds (default 600).

## Registering a project

A project is an operations directory holding `korapy.toml`, plus one
host registration per host. In the inline layout the ops directory is
the project clone itself. In the split layout the agent side lives in
a separate ops root (`korapy init --ops PATH`) and the clone is
touched only through `core.hooksPath` and `.git/info/exclude`.
Register from the clone:

```sh
korapy init --plan
korapy init
```

`--plan` prints the diff and writes nothing. `init` detects the
project, writes `korapy.toml`, `agents.overlay.md` and the hooks, and
registers the host. `--force` replaces an existing `korapy.toml` or
registration with different content, `--no-register` skips the
registration, and `--set key=value`, `--runtime`, `--cap` and
`--test-cmd` override detection. `korapy config show --origin` names
the layer every setting came from. What you should see from `--plan`
is the entry `init` would append: one `[[repo]]` block naming the
tracker repo, the clone path and the checks.

```toml
# korapy.toml, in the ops root
[[repo]]
name = "app"

[repo.clone]
path = "."
default_branch = "main"

[repo.checks]
test = "make test"

[repo.tracker]
repo = "example-owner/app"
variant = "labels"
```

`name` is the entry `launch`, `tail` and `stop` take as REPO.
`clone.path` is the main clone relative to the ops root;
`clone.default_branch` defaults to `main`. `checks.test` is the test
command the agent and takeoff run. `tracker.repo` is the
`owner/name` the adapter talks to (detected from the clone's origin
remote when unset); `tracker.variant` is `labels` or `board`. A board
entry adds a `[repo.board]` table mapping the project board, written
by `korapy github setup`, never by hand.

Profiles select the runtime and model chains per ticket and role.
Every project declares its own default (`korapy init` writes this for
you); there is no shipped default, so a launch with no declared or
selected profile fails fast instead of running a setup nobody chose:

```toml
[profile]
default = "default"

[profiles.default]
runtime = "muse"

[profiles.default.models.default]
chain = ["provider-a/model-x"]
```

Each entry names a provider from the accounts pool as
`provider/model`; an unknown provider is exit 4. The per-launch
overlay drops exhausted providers from each chain, so a launch routes
around quota that is gone; when a role has no live provider left, the
launch refuses with exit 75. Inspect resolution with:

```sh
korapy profile list
korapy profile show --repo REPO --ticket N --role worker
```

Eligibility is one line in the host registration
(`~/.config/korapy/projects.d/NAME.toml`), not code. The ready-made
policy needs no writing:

```toml
eligibility = "korapy.policies:basic"
```

It selects open, unheld, unblocked tickets with no linked pull
merged since the claim start (a ticket whose
work landed during its claim stays withdrawn, so no new
round starts on landed work), weighted by board priority. When
`board.ready` names a label in the top-level `[board]` table, only
tickets carrying that label select: `korapy init` writes
`ready = "ready"` for new projects, while existing projects keep
dispatching everything until they set it. A ticket
with an open linked pull stays selected: the gate refuses the fresh
start on it, routes a finished worker to a reviewer (even when its
claim is already released, given exactly one open pull), and
grades an approving record as merge-ready, so the row stays visible
instead of reading as withdrawn. The same file carries the project's slot
`floor` and `ceiling`: with the host total full, a project below its
floor still starts, and a project at its ceiling does not.

A project with its own board rules writes a small policy module in its
own ops root, beside `korapy.toml`, and names it in the same one-line
registration:

```toml
eligibility = "lead_policy:eligible"
```

The ops root is first on the import search path while the module
imports, so the file needs no installation; when the same module name
exists elsewhere, the ops root's copy wins. `korapy doctor` verifies
the entry resolves, and its `drive-projects` row names the file each
project's entry loaded from. A board whose Status column gates the work, for
example, starts only tickets whose Status reads Ready:

```python
# <ops root>/lead_policy.py
from korapy.eligibility import StartRequest

READY = "Ready"


def eligible(rows, *, now):
    return [
        StartRequest(repo=row.repo, number=row.number, kind="start")
        for row in rows
        if row.extra.get("board_status") == READY
    ]
```

Board columns (`Status`, `Priority`, `Area`, `Pool`, `Blocked by`)
arrive on each row's `extra` map, so the same shape filters on any of
them. A project whose entry does not import, or whose answer has the
wrong shape, is skipped for the pass with an error line naming the
project, the module and the reason; every other project still runs.
The contract and the ready-made policy are in
[`04-dispatch-loop.md`](04-dispatch-loop.md).

Labels and the board come from one verb. It creates the missing board
labels on the tracker (existing labels are left alone), provisions the
board for board entries, and writes the `[repo.board]` mapping into
`korapy.toml`:

```sh
korapy github setup --plan
korapy github setup
korapy github setup --board --populate
```

`--plan` prints what setup would do and changes nothing. `--board`
provisions the board too (for a labels entry, pre-provisioning before
a flip). `--populate` adds the tracker repo's open issues missing from
the board. Exit 1 means everything was already kept or something was
refused; exit 3 means a repository failed.

One label holds a ticket for the maintainer: `board.hold_label` (default
`hold`). The basic policy never selects a held row, and `resume`
refuses with exit 1 while the ticket carries it. The maintainer removes the
label when the ticket is workable again.

## The loop

One dispatch pass syncs the board store from the tracker, claims
proceeding tickets through the store, launches workers through the
launch path, then mirrors the outbox. Preview it without taking the
lock or changing anything:

```sh
korapy drive --plan
korapy drive
```

What you should see from `--plan` on an idle host is the candidate
table and its summary:

```text
plan: 0 candidate(s), would start 0
```

A real pass ends with the same shape under the `pass:` label, plus
`resumed`, `fixed` and `reviewed` counts when the pass did that work.
Each repo syncs and mirrors through its own tracker. The pass holds
the single-instance lock and exits 2 when another pass holds it. In
hub mode the hub claim comes first, and an unreachable hub exits 3.

To freeze the loop without touching the timer, hold it with
`korapy freeze`. `start` stops new starts at once, waits reporting
each poll until no agent is live, and records the freeze with its
reason; `--until` names the tickets whose close ends the freeze by
itself on the next pass (closed tickets, not the merge itself),
and `end` resumes by hand:

```sh
korapy freeze start --until myrepo#7 --reason sweep
korapy drive --plan
korapy freeze end
```

What you should see while the freeze stands is
`korapy drive: paused: frozen: sweep` and exit 1, with
nothing started. The state lives directly in the state dir
(`drive.freeze` beside `drive.pause` and `drive.lock`); the dashboard
names the freeze and a freeze past `freeze.max_age_s` warns in
`korapy doctor`, so one left on after a crash never blocks starts
silently.

For a bare pause with no drain and no record, write the pause file
yourself. Its first line is the reason humans see:

```sh
echo "deploy freeze, back soon" > ~/.local/state/korapy/drive.pause
korapy drive --plan
rm ~/.local/state/korapy/drive.pause
```

Repeat the pass on a gap with the user timer:

```sh
korapy drive install-timer
```

That writes the `korapy-drive` user units, reloads the manager and
enables the timer. The gap is baked from `drive.period` at install
time (default `5min` after the previous pass ends, with no catch-up
when a pass overruns), so a new gap needs a
reinstall, which overwrites hand edits to the installed units. If you
pinned the old calendar value (`drive.period='*:0/5'`), rewrite it as
a timespan (for example `5min`) and reinstall: calendar shapes are
rejected now. The installed service carries the unit binary's
directory first on PATH, then the system directories: a user unit
inherits the user manager's thin PATH (no per-user bin dir), so
without that line the pass would find `korapy` (absolute `ExecStart`)
but no bare reader or runtime binary it spawns, while the same
command works in a shell. Units installed before that line read
stale: reinstalling rewrites them and the step reports `installed`
(or `unchanged` when nothing moved, still ensuring the timer is
enabled). The shipped service kills a pass hung past 900 seconds
(`TimeoutStartSec`), whatever the gap, and `korapy doctor` warns on a
pass start that old with no pass end. The shipped service also starts
the failure reporter through `OnFailure=`, so a loop that keeps
failing records a failed-pass episode even when the loop cannot
report itself. A pass that only lost the single-instance race (exit
2) stays quiet while the holder still runs instead of re-announcing
the last failure. Units installed before that reporter existed still
start passes but never report their failures: `korapy doctor` warns
on the `drive-timer` row, and a reinstall fixes it. Passes
never install the timer themselves; installing is an explicit operator
step. There is no dry run: `install-timer` refuses `--plan`.

Claims are the loop's memory. The board store grants each ticket to
one holder agent id with an epoch. Only the holder with the matching
epoch can refresh or release the claim. When a pass finds work whose
agent died, it releases the dead claim and says so, keeping the epoch
so the next grant fences a stale holder still acting on the old one.
In hub mode each grant carries the hub's fencing epoch too, and a
local epoch the hub superseded skips instead of restarting. The
operator override for hub mode force-releases one ticket's claim,
keeping the epoch, and logs the reason:

```sh
korapy hub release REPO N --reason TEXT
```

In hub mode also install the heartbeat timer next to the drive
timer, so held claims renew between passes:

```sh
korapy hub install-timer
```

That writes the `korapy-hub-heartbeat` user units, reloads the
manager and enables the timer, which posts a `hub heartbeat
--once` beat every `hub.heartbeat_s`. The gap is baked at install
time, so a new gap needs a reinstall. A refused configuration
exits 4 at once; a down hub retries every beat until it is back.

Workers and reviewers ride the same loop in different roles
(`worker`, `reviewer`, `triage`, `research`). Resume and fix rounds for
already-claimed tickets go before new starts, so in-flight work is not
starved by new tickets, and review waits its turn with the starts.
Each role keeps its own session, so resuming the worker never picks up
a reviewer's session. Watch and stop them by ticket:

```sh
korapy launch REPO N --role worker --title TEXT
korapy tail REPO N
korapy tail REPO N --last 20
korapy agent list
korapy stop REPO N
korapy resume REPO N --message TEXT
```

`tail` shows the newest session of a role (default worker);
`--last` keeps the last lines. `stop` ends the ticket's live agents
that its own log proves it started, also under an earlier unit prefix
while the registry still records them as this project's: exit 1 when
none is live, exit 2 when a live unit not proven ours is left running
(named, never stopped). `resume` starts the ticket's newest session of a role
in a new unit; it needs `--message`, and while the ticket carries the
hold label it refuses with exit 1.

The fix-round rules decide when a review sends work back.
`drive.fix_round_threshold` (default `normal`) is the lowest review
finding severity that still opens a fix round. A `block` verdict
always wants one, even with no findings. An approving verdict
(`approve` or `approve-with-findings`) wants one only when a finding
meets the threshold: lows alone are merge-ready and stay in the record
for the coordinator to file as issues. A fresh start never launches on
a ticket with an open linked pull request.

Fresh starts and the budget close the loop.
`drive.max_starts_per_day` (default 50) caps fresh starts per UTC
calendar day (`0` disables the cap): only `start` and `research`
launches count, never a resume, fix, review or restart; plans never
count. The quota gate and the host budget are the real brakes. Once
the cap stops a start the pass exits 1; the counter lives in the
state dir (`drive.starts.json`) beside the journal
(`drive/journal.jsonl`).

### Areas: a worker limit per label path

Two tickets editing the same corner of a project should never run at
once. Opt in per project with a label prefix in the ops root, then
label the tickets:

```toml
[drive]
area_prefix = "area:"
area_cap = 2

[drive.area_caps]
"area:ci" = 1
```

A ticket carrying `area:ci` names the area path `ci`; a ticket
carrying `area:ci:suite` names the child path `ci:suite`. A parent
area overlaps every child, and children overlap their parents, never
their siblings: with the default `drive.area_cap` of 1, one live
worker on `area:ci` holds the whole lane, while `area:ci:suite` and
`area:ci:lint` run side by side. A higher cap runs that many workers
per area, and `drive.area_caps` overrides single areas (the longest
matching override wins). A ticket with no area label always passes
the check, and a ticket with several area labels holds the union.
While a higher-priority ticket (`priority:high` over
`priority:normal` over `priority:low`) waits on a full area, no
lower-priority ticket starts there.

A refused start names the ticket and the area:

```text
app#12: area `ci` held by app#34 (agent `drive-abc`), start refused
app#13: area `ci` drains to app#12 (priority `high` waiting), start refused
```

The limit releases with the claim, or with the pull request when
`drive.area_hold_until_merged` (default true) keeps it held through
review. A project that maps a board area column and uses area labels
at once gets a `korapy doctor` warning: the check reads only the
labels. Every refusal lands one `area` count in the journal, so the
snapshot drive section measures the cost. During a known pulls outage
the held areas fail closed; set `drive.area_fail_open` to read
claim-held areas only until the listing heals.

## Driving as a coordinator

One coordinator per project drives the loop above through a lease, a
logbook and an event queue. `KORAPY_PROJECT` names the project when
`--project` is not given. The verbs:

```sh
korapy sync --push
korapy sync --resync
korapy snapshot
korapy snapshot --json
korapy coord events --project NAME
korapy coord wait --project NAME --timeout SECS
korapy coord ack --project NAME EVENT_ID
korapy review show REPO N --pr 7 --head SHA
korapy review record REPO N --commit SHA --verdict approve --author WORKER
korapy takeoff --body FILE --test PATH
korapy takeoff --plan PATH
korapy push
korapy merge REPO N --pr 7 --head SHA
korapy merge REPO N --pr 7 --head SHA --method squash --plan
korapy heavy run --plan -- make check
korapy heavy status
korapy mirror --limit N
```

`sync` feeds the board store from the tracker's change feed
(`--resync` rebuilds from the full listing, `--audit N` re-reads the N
rows verified least recently, `--push` mirrors the outbox after). A
board repo runs the feed step and then the board step. A complete
board step also adds the tracker's missing open and recently closed
issues to the board, up to `board.add_per_pass` per repo per pass; a failed add
is logged with the issue number and retried on the next pass, and a
rate limit stops the adopt with the rest left for the next pass. Every
board step also sets the Status column from the derived state for a
mapped project, up to `board.status_per_pass` per repo per pass. Exit 1 when
nothing changed or the only failures are refused reads, 3 when the
tracker is unreachable, 4 when stored rows are corrupt and nothing
synced. `mirror` pushes queued writes oldest first; exit 0 when a
write landed, 1 when nothing was queued, 3 when every attempt failed
or a rate limit stopped the pass with nothing sent.

`snapshot` is one read-only view of the host: agents, quota, capacity,
resources, disks and the drive section. `--json` prints the stable
document the dashboard serves.

`serve` runs the read-only dashboard API on loopback, default port
8420, so `http://127.0.0.1:8420/` in a browser is the dashboard.
A wider bind needs `--allow-remote` and a token file (mint one
with `korapy serve --new-token`; the page asks for it once). On a
loopback bind no token is needed, but every request must carry a
loopback `Host`: requests with a foreign `Host` (such as a DNS
rebinding page) answer 421 before routing or auth.
Startup prints that URL; `--port N` overrides `serve.port` for one
run, and `--port 0` picks a free port for a second or throwaway
instance. A held port exits 2 with the `--port` fix in the message.
`--snapshot-file PATH` serves a saved snapshot document instead of
the live host, so the page can be developed and screenshotted
without a running fleet; `docs/assets/dashboard-fixture.json` is a
committed example. Board, tail, events and journal still read the
live host in fixture mode; the peek route answers the fixture's
`peek` entry.

Keep the API running past a reboot or a stop with the user unit:

```sh
korapy serve install-unit
```

That writes the `korapy-serve.service` user unit, reloads the
manager and enables and starts it, so `korapy serve` restarts on
loopback with `Restart=always`. The bind and port are baked from the
`serve.bind` and `serve.port` settings at install time, so a new bind
or port needs a reinstall, which overwrites hand edits; a non-loopback
bind is refused, as it is by `serve`, and an ephemeral port 0 is refused
too, since the unit would restart on a new port every crash. A second
run reports `unchanged`
and still ensures the unit is enabled and started. `korapy serve
install-unit --uninstall` stops, disables and removes the unit, and
exits 1 when nothing is installed.

The page is vanilla JS and CSS, no framework. Home answers one
question first (all fine, what runs, what needs me) with the
server's verdict sentence, the needs-you list, the running agents,
the per-project pipeline and the tightest limits. Tickets shows the
pipeline per project with a detail that answers why a ticket waits.
Limits names every allowance and cap with a "so what" sentence and
everything held or waiting. Log merges every project's activity.
The agent pane opens from any agent row with a live peek. The go-to
palette (`:`) jumps to a ticket, an agent or a view; deep links
(`#/tickets`, `#/limits`, `#/log`, `#/t/<n>`, `#/a/<id>`) name every
view. Backend mode, API and schema versions read as a small footer
line. The freshness line reads "data as of ..." from the snapshot's
own clock, never the browser's; a failed poll greys the page instead
of passing old data for current. Keys: `g h`, `g t`, `g l`, `g o`
switch views, `j`/`k` move, Enter opens, `p` toggles the peek, `n`
jumps to the first needs-you item, `/` filters, `:` opens go-to, `?`
lists the keys; every key action also works by click. A
light/dark/system toggle sits in the top bar.

`coord events` lists what is open (`--all` includes resolved rows);
`coord wait` blocks until an unresolved event exists (or the timeout,
default forever) and prints the batch. `wait` and `events` only read.
`coord ack` resolves one event by its id from `wait`. Timeouts belong
to `wait`: `events` rejects `--timeout`. The lease and the logbook
live under the same command; `korapy coord --help` lists `acquire`,
`status`, `heartbeat`, `release`, `takeover`, `log`, `followup`,
`handoff` and `brief`.

`review show` prints the record a commit has, or inherits across a
clean merge-up of the PR base, with every finding. The commit must be
the PR head. Exit 0 only for `approve` or `approve-with-findings`.
`review record` states one verdict on one commit of a ticket, once; a
self-review (reviewer naming the change's author as its own reviewer)
is refused. A record counts only when its reviewer is a unit the
drive started in a reviewer-role session for that ticket and its
session lies under that leaf (`--session` defaults to
`$KORAPY_SESSION`, which every unit carries): anything else fails
the review rows, so a coordinator shell cannot approve a change by
hand. Findings attach as repeatable `--finding severity:text`
with severities `high`, `normal` and `low`. A finding no code change
can satisfy takes `--unfixable-finding severity:text` instead: the
loop files it as a follow-up rather than sending the ticket back.

`takeoff` is the project-level gate before a PR: the remote base (read
fresh, never from a local tracking ref), the ticket worktree, the
commit rules, the body link and review record, the leak guard, the
approving review record on the head commit, and the `checks.takeoff`
commands. Without `--body` the body check is skipped. Repeatable
`--skip NAME` waives one policy check (`commits`, `em-dash`, `body`,
`leak`, `review`, `checks`) and records the skip; the identity checks
(`base`, `worktree`) cannot be skipped, and an unknown name is exit 4.
`--plan` resolves each check without running the configured commands.
`--test` also runs `checks.test` when it is not already listed.

`push` pushes the branch, verifies the remote ref and retries once.
`merge` merges one PR after proving it mergeable, one merger per repo:
open at the pinned head, with an approving review record, green checks
and no fork. The method is `--method` when given, else the
`merge.method` project setting (a squash by default, or a merge commit
that keeps the branch commits). Only `checks` can be skipped, and
`--plan` reports every row and the lock state without taking the lock
or merging. Retry a refused merge never; retry a held lock after a
sleep:

```sh
while true; do
  korapy merge REPO N --pr 7 --head SHA --json > merge.json; code=$?
  [ $code -eq 0 ] && break
  [ $code -eq 2 ] && sleep 30 && continue
  exit 1
done
```

`heavy run` queues one heavy command and runs it in a transient scope
with CPU and memory limits, releasing the slot on exit; `--plan`
reports the verdict without queueing or running. Everything after
`--` is the queued command. `heavy status` is the rollup of the lane:
holders, waiters, learned costs and the last few recent rows. An empty lane is an empty list,
not a failure.

Suites share one test lane across agents on a host: `korapy lane run
--name tests -- CMD` takes one of `lanes.tests` slots (default 3) and
runs the command, waiting in a queue otherwise, but only when the lane
switch is set (`LANE=1`, or `KORAPY_LANE=1` in the environment);
without it the command runs at once with no queue; a wait past
`lanes.wait_s` exits 75, and the command's exit passes through
unchanged. `make check` runs the suite once on the pinned interpreter
(the full matrix stays in CI with `make check MATRIX=1`), and one green
proof per tree is written once and reused by the takeoff ritual, the
push gate and the ship, so a ticket pays for the suite once per tree.
The drive pass refuses fresh starts while the one-minute load per cpu
sits above `admission.max_load_factor` (default 1.2); the launch
re-check enforces caps without re-reading load. `korapy doctor`
carries a `test-lane` row saying whether the host can carry a higher
agent count.

A renamed tracker repository keeps its issues, so plain reads keep
working through the forge redirect; but the board store keys every
row by the old `owner/name`. `korapy repo rename` moves those keys
after you rename on the forge:

```sh
korapy repo rename OLD NEW --plan
korapy repo rename OLD NEW
```

`--plan` prints what would move and changes nothing. The move itself
migrates items, claims (agent and epoch kept), the outbox and the
sync cursors in a single transaction. Session directories and review
records are keyed by the short `[[repo]]` name and are not touched
(see #479). The verb refuses with exit 2 while a live or stale agent
entry or a live-held claim names either name, or while a drive pass
holds its lock. A stale entry is an agent that died without closing:
confirm nothing runs under its id, clear it with `korapy agent done`
ID, and retry. Every successful migration leaves a timestamped backup
beside the store; only the newest backups are kept and older ones are pruned.
To restore one, stop the loop and copy it back over the store file.

Run the move while the repo is quiet: pause the loop with the pause
file (the loop section above), stop the repo's agents (`korapy stop
REPO N` per ticket) until `korapy agent list` shows none live, run
the verb, point the clone's origin remote at the new URL and set
`tracker.repo` to the new name, then remove the pause file and
re-run `korapy doctor`.

Exit codes are a public interface; scripts branch on them. The full
table lives in [`commands.md`](commands.md): 0 is success (under
`--plan`: the plan holds), 1 means nothing to do or a gate said no, 2
means a lost race, 3 an unreachable host, 4 a usage error, and 75
means no free slot, so try later.

An empty event queue is not a failure: `coord events` prints an empty
list and exits 0. Scripts that need an exit code use `coord wait` in a
loop and reserve `--follow` for watching.

The review gate is proof that a separate reviewer looked. The merge
gate reads the same record the takeoff gate reads, so the two cannot
disagree:

- The reviewer is never the author. A record naming the author as its
  own reviewer is refused when recorded.
- The review happens in its own session. Each role keeps its own
  session, and the record names the reviewer's session.
- The record comes before the merge. `merge` needs an approving record
  on the pinned head; `takeoff` needs one on the gated commit. A
  missing record, a blocking verdict or a moved head refuses with
  exit 1.
- The record is the machine fact. The reviewer's full prose stays in
  the reviewer's session log; nothing is copied into a second artifact
  that could disagree with the record.

Dispatch a separate reviewer before every PR: a different agent, not
the author, with no stake in the change. The dispatch asks one
question and states an expected duration and a hard limit (at least
three times the expectation). `korapy budget` derives that block from
the diff so it is reproducible rather than hand-picked:

```sh
korapy budget --repo REPO
```

A ticket waiting on the maintainer carries `needs-decision`; the loop never
starts it until the maintainer answers. Answer with an `Options:` block
on the ticket, then record the chosen answer so a later reader finds it
without reading chat:

```sh
korapy decision record REPO N --decision TEXT --why TEXT --project NAME
korapy decision record REPO N --decision TEXT --why TEXT --reversible yes --confidence high --settles TEXT --open TEXT --reopen-when TEXT --follow-up 8 --project NAME
```

The first form records a plain decision; the second shows the optional
fields for a partial decision or a deferral with a trigger (`--settles`
what it settles for now, `--open` what stays open, `--reopen-when` the
trigger, `--follow-up N` each follow-up ticket, repeatable). The verb
first probes the ticket read-only, then writes
`decisions/YYYY-MM-DD-<slug>.md` in the ops root, then posts one
comment carrying the decision line, removes `needs-decision` so the
loop picks the ticket back up, and appends a `decision` entry to the
coordinator logbook. A local failure before the file lands runs no
tracker write, so the retry starts fresh; a retry that finds its file
replays only what is missing (it lists the ticket comments and posts
only when the decision line is absent as a whole line, removing an
already-removed label succeeds, and a missing logbook entry is
appended), reusing the first filename whatever date the retry runs on.
The file is written once and the comment posts once. Each TEXT flag
stays one line: an embedded newline is a usage error. Record one
decision at a time: the verb takes no lock. Exit 0 recorded, 4 usage,
3 tracker unreachable.

### The coordinator role and the verb manifest

A coordinator run starts from the built-in role prompt instead of
private notes:

```sh
korapy launch REPO N --role ROLE
korapy prompts show ROLE
```

`ROLE` is `coordinator` for this work. The prompt states the sweep
and its cadence, what the coordinator may decide alone, what always
needs a maintainer, and how to hand off. `korapy verbs --json`
lists every verb once with its flags, its read or write access, its
`--json` schema version and its exit codes, so a shell loop and any
future surface build on the same listing the reference checks.

The agent-facing version of this section is `skills/coordinator.md`:
the same verbs, exit codes and gate rules, written for the coordinator
instead of the operator.

## Troubleshooting

Each symptom below names the command to run first and what its answer
means. The diagnostic commands only read; `mirror` and `sync` write.

| Symptom | Run | What it means |
| --- | --- | --- |
| Nothing starts | `korapy drive --plan` | The candidate table names one reason per ticket. `0 candidate(s)` with exit 0 means nothing is eligible, not that the loop is broken. A `paused:` line means the pause file is in place. |
| Still nothing, no reason above | `korapy doctor` | A `fail` row stops the loop before tickets: fix the named row first, usually registration, quota readers or the tracker. |
| A worker restarts or looks wedged | `korapy tail REPO N` | Shows the newest worker session. Pair it with `korapy agent list`: an agent the registry calls stale died without closing, and the next pass restarts its work. |
| A ticket never starts | `korapy ticket lint --repo R N` | Names what the loop trips on before it files or while the ticket sits open: privacy (R1), a bare ref to a pull request or nothing (R2), dependency wording that creates no dependency (R3), missing acceptance (R4), or a missing type, priority or milestone (R5). |
| A claim looks stuck | `korapy drive --plan` | The next live pass releases dead claims itself and prints whom it released, keeping the epoch. In hub mode, `korapy hub release REPO N` force-releases one ticket now. |
| The host looks overloaded | `korapy snapshot` | The `pressure` line and the `resources` charges say whether load, memory or the budget is the ceiling. `korapy disk` adds the reclaim plan, largest first. Launches refused by either read exit 75. |
| GitHub rate limits | `korapy gh-calls --since 1h` | Per-caller and per-minute totals with throttled calls and query shapes. `korapy mirror` exits 3 when a rate limit stops the pass with nothing sent; `korapy sync` exits 3 when the tracker is unreachable. |
| Pushes fail from an agent, or commits never reach the remote | `korapy doctor` | The `push:` row per project: ok means SSH works, ok with a note means the HTTPS fallback is in use (the SSH agent is unusable, so SSH GitHub addresses are rewritten to HTTPS through the host `gh` login), fail means neither path works. A fail names both fixes: restore the SSH agent (or add a key usable without one), or run `gh auth login`. A launch or `korapy push` with neither path refuses with exit 4 instead of starting work that cannot land. |

```sh
korapy drive --plan
korapy doctor
korapy ticket lint --repo R N
korapy tail REPO N
korapy agent list
korapy snapshot
korapy disk
korapy gh-calls --since 1h
korapy mirror --limit N
korapy sync --push
```

## Upgrading, backups, and where state lives

Quiesce the loop before an upgrade: hold the dispatch loop until no
agent is live, reinstall from a fresh checkout, check health, then
resume:

```sh
korapy freeze start --reason upgrade
make install
korapy doctor
korapy freeze end
```

`freeze start` stops new starts at once and waits, reporting each
poll, until no agent of a registered project is live, then records
the freeze with its reason. `doctor` must read all ok before the next
pass runs, and `freeze end` resumes dispatch. The shims agents exec
run from the same checkout, so never `make install` under a running
loop: an upgrade landing mid-pass can strand live agents on the old
code.

Every migration leaves an owner-only backup beside the store before
bumping the schema version, and a quiet day leaves one daily backup;
only the newest backups are kept (`board-backup-*.sqlite` beside
`board.sqlite`). A routine backup that cannot be written is skipped
quietly and retried on the next open, so it never blocks a pass; the
gap only matters at restore time. When the store fails to open, the
error names the newest backup and the rebuild command: while the loop
is held, restore the backup file over the store, or rebuild with
`korapy sync --resync`.

A named release installs without a checkout. Each pushed `v*` tag
builds a GitHub release carrying the wheel, the sdist and `SHA256SUMS`:
fetch the wheel and the checksums, check the wheel against them, then
install the file (`example-owner` stands for the repository owner):

```sh
curl -fsSLO https://github.com/example-owner/korapy/releases/download/v0.2.0/korapy-0.2.0-py3-none-any.whl
curl -fsSLO https://github.com/example-owner/korapy/releases/download/v0.2.0/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
uv tool install --reinstall korapy-0.2.0-py3-none-any.whl
korapy --version  # the installed release and its build commit
```

`korapy --version` names the running release, for example
`korapy 0.2.0 (commit 0123456789abcdef...)`, so a failed upgrade names
what to go back to. Roll back by reinstalling the previous wheel the
same way: keep the last working wheel file beside the new one until
the replacement has proven itself, then run the install line above
against the old file and confirm with `korapy --version`. The rollback
keeps the previous wheel: never delete the last working wheel until
one passing `korapy doctor` and one passing `korapy drive --plan` have
run on its replacement.

Back up the store while the loop is quiet. Pause the timer's effect
with the pause file (the loop section above), wait for any live pass
to release the lock, then copy the state dir. In hub mode, export
first, because the hub database lives under its own dir:

```sh
korapy hub export --file PATH
korapy hub backup --to PATH
korapy hub import --file PATH
```

`export` writes hosts and claims with epochs as JSON, without token
material; `import` loads an export into a fresh hub, keeping every
epoch (it refuses a hub that already holds state, and hosts are
re-added afterwards); `backup` copies the hub database to a path and
refuses to clobber. Restore a backup by replacing the file while the
hub is stopped.

Where state lives, so the copy covers it:

- The config dir (`korapy paths config`, default
  `~/.config/korapy/`): `config.toml`, `accounts.toml`, the
  `projects.d/` registrations, and the dashboard API token file.
- The state dir (`korapy paths state`): the board store
  (`board.sqlite`) and its `board-backup-*.sqlite` backups, the
  drive lock, pause file and day counter, the
  drive journal (`drive/journal.jsonl`), the quota ledger
  (`quota.json`), and the sessions tree. Never hand-edit the store:
  the pass, `sync` and `mirror` own its writes.
- The host ledger beside the XDG state base (not under
  `KORAPY_STATE`): `host-resources.json` with the
  `foreign-claims.d/` directory and the state-dir marker.
- The cache dir (`korapy paths cache`): scratch files such as PR body
  drafts. Safe to drop; `korapy disk --apply` removes only safe
  `pr-body` and `session` rows and never worktrees.

Contributor toolchain upgrades (ty, uv, ruff) ship in their own PR with
the diagnostic diff in the body; the pinned rule set and the procedure
live with the development workflow in `CONTRIBUTING.md` (Type check
rules), which is the one source `tests/test_typecheck.py` pins. The
lint gate is `make lint`: the format check plus `ruff check` with the
measured rule set and the seam bans from `pyproject.toml`.
