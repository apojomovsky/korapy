# 05: the dashboard API (`korapy serve`)

Status: built (S1-S5 ship as `serve.py`; S6 is the takeoff ritual). This doc fixes a read-only HTTP API over the
fleet state korapy already keeps, served by a new `korapy serve` verb
from the standard library only. Nothing here changes the snapshot
schema, the registry, the board store, the coordinator files, quota,
admission, exit codes, or any existing CLI verb, so `README.md` needs
no change. The only index change is the row for this doc in
`docs/README.md`.

Conventions: "dashboard" means any UI owned by a project or a user,
never by korapy. Field names below reuse the existing builders
(`snapshot.build`, `quotacli.snapshot`, `board.Store`,
`coord.read_entries`, `coordevents.read_events`, `launch.tail`) so the
API has no second resolver for any fact. Shapes quoted from those
modules were read from the tree; anything needing a live run is marked
UNVERIFIED with a safe way to learn it.

This doc was step 1 of milestone 2 ("Put
the local API in front of everything on one host"). The hub
design in `08-hub-multihost.md` follows instead of the old peer
plan; this doc keeps every choice the hub needs (host
identity, cursors, Bearer token) without designing the hub.

## 0. Where it fits

One new module, `src/korapy/serve.py`, plus a `serve` section in
`settings.py` and a token path helper in `paths.py`. The server is
`http.server.ThreadingHTTPServer` from the standard library, GET only,
on loopback by default. Every endpoint reads the same local files the
CLI already reads and calls no other tool: no `gh`, no network, no
`systemctl`, no runtime binary. The GitHub rate budget is never
touched by a read (section 6).

## 1. What the API serves, and what it does not

The single source of truth is the `korapy snapshot --json` document
(schema version 15 today): `schema_version`, `fleet_header` (host, now,
`tz_offset_s` and `now_iso` carrying the machine's local offset, `stale_s`
carrying the registry's quiet bound in seconds, the bound the `status`
word reads,
`ops_root` carrying the ops root the server serves from (absent when
unknown: only a root holding `korapy.toml` stamps, never a bare
registered fallback, so senders know when to scope their writes
with `--root`),
live/stale/finished counts), `agents` rows (id, project, repo, number,
runtime, role, profile, model, title, state, the one server-decided
status word `status` (`running`, `quiet`, `lost`, `failed`, `ended`,
from `dashboard.agent_status` over the row's state, derived word, idle
time and command), the starter `started_by` (`loop`, `coordinator` or
`hand`, recorded at launch and absent when the entry predates it, so
absent always means unknown), the panel facts `derived`,
`idle_s`, `doing`, `doing_source` (the tier the `doing` line leads
with: `note`, `ticket`, `command`, `unpushed` or `unknown`) and the screen-safe
phrase `activity`
(`dashboard.activity` over `doing`: the tool or verb plus a basename,
at most 40 characters, never an absolute path or a credential), the
long-runner verdict `typical_s` and `long` (`dashboard.long_running`
over the running time and the registry's ended runs), the busy-command
facts `command` and
`command_age_s`, started_at, last_seen, note: `title` is the
ticket's board title, null when the ticket is unknown; `command`
names the command a live, busy unit is blocked on and `command_age_s`
its age in seconds, both null when the unit is idle, dead or unread;
busy means a child younger than the heartbeat, or tree CPU time
advanced since a recent previous sample within `registry.stale_s`
(lifetime CPU alone never counts, and neither does a sample older
than the stale window);
a live or finished row whose worktree holds local commits ahead of
the remote branch reads `N local commits unpushed` instead of every
tier below (from the loop's push-notice file, with no per-snapshot
git read, so the agent table shows the count the loop noticed: the
last observed count, refreshed or cleared on the ticket's next
resume, so a worker who pushes between passes keeps the line until
then);
otherwise a live row reads its heartbeat note as `doing` while fresh (a
note within `dashboard.NOTE_FRESH_S`, 20 minutes), else the ticket
sentence (`PR N open`, `CI red on PR N`, `CI running`, `reviewer
running`, `waiting for a free slot` (or `waiting for a slot (kind)`
while a refused launch backs off), each with round and with stage
except while CI runs, where the watch implies review, all from
the snapshot's own ticket rows), else the humanized busy command
(`container build or test`, `waiting for CI checks`, `running make
<target>`, `running a command`, each with the command's age, never
raw argv), else `unknown`; a stale note reads with its age beside
the sentence or command, never silently dropped. Stale rows never
show the count. A silent, idle row
past `registry.stale_s` reads `stalled`, so a long suite's standing
shows, never a stall word. `doing` stays in the
row payload (raw, for API consumers) but no shipped dashboard renders
it: the web list and the web agent pane read `activity` and never
print a raw command line; terminal screens parse the new per-agent
fields and carry them for the coming Agents screen, which renders
them in a follow-up, so Running now keeps its current columns until
then), `agents_summary` (the
role, status and running-long counts as one object: `by_role` plus
`by_status`, each
a name-to-count map over the listed rows, plus `long` over the
running and quiet rows the server marked long, computed once by
`dashboard.agents_summary` over the agent rows; the web card reads
that field instead of counting rows (terminal screens follow in the
Agents screen), and it mirrors the agents error
body when the rows never built), `tickets` rows
(repo, number, title, project, pipeline `stage`, `round`, open
`blocked_by` refs, linked `pull`, `since`, the drive's latest `wait`,
board `board_status` with `board_matches`), `pipeline` (the pipeline
counts as one object: `total` per stage plus `by_project` per
project per stage, each keyed by the seven `tickets.STAGES` words in
pipeline order and computed once by `tickets.pipeline_counts` over
the tickets rows, so both dashboards read the same field instead of
counting rows; it mirrors the tickets error body when the rows never
built),
`quota` (per
provider state, windows, read_at, stale, mark, reader, error, plus the
honest-panel facts `source`, `read_failed` and `error_trimmed`; a
provider whose reader failed keeps the same keys with `windows` and
`mark` null, `stale` true, `stale_reason` `reader failed`, the recorded
`error` text and the last attempt as `read_at`, so one failing reader
never breaks the decode and the failure stays visible),
`capacity` (total_cap, repo_cap, live, by_project, pending), `disk`
(per path totals or per path error), `resources` (charged and measured
use plus `pressure`, which carries the host facts `ncpu`, `load_1min`,
`mem_total_mb` and `mem_available_mb` the dashboard gauges divide by),
`attention` (needs-decision questions, ready-to-merge rows, answered
research findings and the
coordinator-handled count from the event queue, `unknown` when the
queue has no reading, plus `doctor_failing`: the failing rows of the
last recorded `korapy doctor` run with their fix text, through the
one record reader in `doctorrecord`; `unknown` when no run has been
recorded, so the poll never runs a check or a GitHub call, plus
`held_attention`: one row per open held ticket carrying priority
`high` or above (the board rank wins over the label when set) and per
held ticket idle past `board.hold_max_age_s`, from the store's labels
with no GitHub calls (`unknown` when the holds inputs
have no reading, empty when nothing qualifies), plus
`merge_refusals`: one row per PR refused longer than
`merge.refusal_max_age_s` (default 3600 seconds), each naming its ref,
the refusing row and its age, from the refusal record with no GitHub
calls (`unknown` when the record has no reading, empty when nothing
qualifies), plus `ui_reviews`: one row per `tui`-scoped ticket whose
latest approving review head has no UI approval, each naming its ref
and the head it waits for, from the UI review records and the session
review records with no GitHub calls (`unknown` when either reading
is missing, empty when nothing waits), plus `pipeline_gave_up`: one
row per `fixing` or `shipping` ticket the pipeline gave up on (past
four pipeline fix rounds while the pipeline row still reads `stuck`),
each naming its ticket, pull request and reason (a re-picked-up ticket
clears; `unknown` when the pipeline reading has none, empty when nothing
gave up)) and `plan` (the next starts with their named
waits, identical waits collapsed with a count and the ticket list,
and the next-pass countdown, `unknown` when the drive journal has no
reading), `github` (the GitHub request budget: `buckets` with one
`remaining`/`limit`/`resets_at` reading per bucket (`rest` for the REST
core budget, `graphql` for the GraphQL budget), `read_at` for the
reading, and `pacing` with the pacer's remaining cooldown
(`cooldown_remaining_s`, `limited`). The reading is the last one the
`gh` seam recorded into its cache file, so no endpoint makes a GitHub
call; both buckets read as null with null `read_at` when nothing has
been recorded yet, rendered as "no reading yet") and `holds` (the
paused/frozen loop with its reason and start, the open tickets wearing
the hold label with null `by`, `since` and `reason` the store does not
record, and the claim-held area locks: open-pull holders need a tracker
read, so the pass-time lock stays wider than this list), and
`needs_you` (one item per thing only the maintainer can resolve, across
every registered project, plus the `verdict` with the counts and the
one plain sentence: see below), `projects` (per-project tracker
`mode` for the Tickets swim lanes), and `limits` (the Limits view's
`verdict` chips plus one `so_what` sentence per metered card:
provider allowance, GitHub budget, slots and host, disk; derived from
the snapshot's own sections by `korapy.limits`, with the effective
`quota.low_pct` carried as the allowance tick. An unreadable source
reads as no sentence and no chip, never an error, while each card
renders its own data-problem note).
`GET /v1/snapshot` returns that
document unchanged, built by the same `snapshot.build` with the same
injected views, so the CLI and the API can never disagree.

Filtered views of the same builders, for cheap polling and for detail
the snapshot only summarizes:

- `GET /v1/agents`: the `agents` list plus `fleet_header`.
- `GET /v1/quota`: the `quota` section plus `now`.
- `GET /v1/capacity`: the `capacity` section plus `now`.
- `GET /v1/disks`: the `disk` section plus `now`.
- `GET /v1/board?repo=&state=&label=&max_age=&limit=&offset=&body=`: board store rows
  oldest first, each with its confidence (`confirmed`, `pending`,
  `dirty`), `fetched_at`, claim holder (agent, host, epoch,
  claimed_at) when held, a `drift` flag per row, and queued
  agent/status overlays. The `drift` flag marks the cards the board
  step recorded as out of step with their issues, the same verdicts
  `korapy doctor` counts in its `board-drift` rows; the reply carries
  their count as `drift` beside `total` (over the filtered rows,
  before paging), so the board view shows the doctor's number. Listing
  goes through `Store.items` (which takes no `max_age` and reports no
  freshness); freshness is computed in exactly one place in the serve
  layer by calling `Store.item(repo, number, now=..., max_age=...)`
  per listed row, so `item()` stays the single freshness resolver. The
  serve layer captures one `now` per request and passes the same value
  to every per-row call, so rows near the `max_age` boundary cannot
  disagree inside one listing. A decision-grade consumer asks for
  freshness with `max_age` and sees staleness in the reply instead of
  guessing it. The listing pages with `limit` (default 100 rows,
  maximum 1000: a larger value clamps, it never errors) and `offset`
  (default 0); the reply carries the page plus `total` and the applied
  `limit` and `offset`, so a poller knows whether it is complete. A
  non-integer or negative `limit` or `offset` is a `400`. The bounds
  live as module constants in `serve.py` (`BOARD_LIMIT_DEFAULT`,
  `BOARD_LIMIT_MAX`), not as settings. `body=0` slims rows for the
  list view the browser polls: those rows drop exactly `body` and
  `extra` while every other key stays identical; missing or `body=1`
  reads full rows, and anything else is a `400`.
- `GET /v1/events?project=`: one project's unresolved coordinator
  events oldest first (`coordevents.unresolved`), each with id, kind,
  ref, evidence, state, first_seen. A `resolved_since` parameter
  includes recently resolved rows for consumers that reconcile.
- `GET /v1/journal?project=&kind=&limit=&cursor=`: the project's
  logbook entries oldest first (`coord.read_entries`), paged by an
  opaque cursor the server mints (the entry index today; consumers
  treat it as opaque). Archives (`journal-YYYY-MM-DD.jsonl`) are
  included when the cursor predates the live file, so a consumer that
  polls slowly still sees a continuous log.
- `GET /v1/activity?since=&limit=`: one feed across every registered
  project, newest first, plus a `shipped` list for the Home screen.
  Entries merge each project's journal (`coord.read_entries`, archives
  included) with its resolved coordinator events
  (`coordevents.read_events`, resolved rows only), each tagged with
  its project (`project`) and source (`journal` or `event`); journal
  rows keep `at`, `holder`, `generation`, `kind`, `refs`, `text`, and
  event rows keep `at` (the `resolved_at`), `id`, `kind`, `ref`,
  `evidence`, `state`, `first_seen`, `resolved_at`. `shipped` lists
  merged tickets with merge time and review rounds, newest first, from
  local records only: closed board rows (merge time is
  `tracker_updated_at`, falling back to `fetched_at`) with the
  review-record count as `rounds` (`repo`, `number`, `title`,
  `merged_at`, `rounds`). `since` keeps entries at or after that
  epoch (timeless rows survive); `limit` pages newest first with the
  same bounds style as the board route (default 100, maximum 1000: a
  larger value clamps, it never errors), and caps `shipped` to the
  same length. A non-number or negative `since` or a non-integer or
  negative `limit` is a `400`. The bounds live as module constants in
  `serve.py` (`ACTIVITY_LIMIT_DEFAULT`, `ACTIVITY_LIMIT_MAX`), not as
  settings. In fixture mode the route answers the fixture file's
  `activity` entry instead of the live host. No tracker or forge call
  runs on this route, so polling it never touches the GitHub budget.
- `GET /v1/tail?repo=&number=&last=`: one ticket's rendered agent
  activity via `launch.tail`, plain text, bounded by a server side
  maximum (default 200 lines, see section 6). This is activity lines
  only, the same output `korapy tail` prints. `?repo=` takes the
  short entry name or the snapshot's tracker spelling, through the
  one route-repo resolver (`timeline.resolve_route_repo`) the peek and
  timeline routes share.
- `GET /v1/peek?repo=&number=&role=&last=`: the selected agent's
  peek document via the one bounded reader in `peek`: the newest 40
  entries from the end of the live session file (the most recently
  written activity of the ticket and role), each line with its
  entry's timestamp carrying the local offset (`--:--:--` when the
  entry carries no time) and its tool call or text shortened to one
  capped line. The read starts at 32 KiB and quadruples toward 40
  rendered entries, never past 1 MiB; each kept entry reads head plus
  count (the newest multi-row entry keeps a bounded body of at most
  10 output rows behind the summary), so a long tool result never
  crowds out the previous messages. An explicit `last` asks for the
  newest lines instead, clamped to 50. `?repo=`
  takes the short entry name or the snapshot's tracker spelling,
  through the one route-repo resolver (`timeline.resolve_route_repo`)
  the tail and timeline routes share. A missing or unreadable
  session answers 200 with `state: not-available`
  (the pane states the miss, never an empty pane); in fixture mode
  the route answers the fixture file's `peek` entry instead.
- `GET /v1/timeline?repo=&number=`: one ticket's progress timeline
  (`timeline.build_timeline`): `{schema, ref, title, as_of, steps,
  events, truncated, partial}` with the twelve fixed steps
  (`filed`, `ready`, `taken`, `worker`, `pull`, `review`, `fixes`,
  `ui_review`, `checks`, `approved`, `merged`, `closed`), each
  carrying `key` (the step identifier: `key`, never `step`), `state`
  (`done`, `now`, `waiting`, `failed`, `skipped`, `na`, `unknown`,
  `next`), `at` (absent when unknown), `approx`, `until`, a capped
  `detail`, and `count` where it counts rounds; the `ready` step ends
  at the first take that led to work while `taken` reports the take
  backing the running worker or pull, and the `fixes` step is
  followed by one sub-row per review round with its own time and
  finding count. When a step or event list spans more than one UTC
  day, the first dated row and every row whose day differs from the
  previous dated row's carry `date` (the ISO day) beside `at`, so a
  day-crossing timeline still reads with its dates. `events` folds
  the ticket's drive-journal entries
  (at most 40 after repeats fold, newest kept, `truncated` when rows
  drop) plus one row per review record; waits fold by code
  (`wait: hold`), starts read as `started`, and no event repeats a
  raw journal sentence. `?repo=` takes the short entry name or the
  snapshot's tracker spelling, through the one route-repo resolver
  (`timeline.resolve_route_repo`) the tail and peek routes share; a
  spelling no project owns falls back to the checkout at the working
  directory, the tail route's rule. Missing `?repo=` or
  `?number=`, a non-integer number, or a number below 1 is a `400`;
  an unknown repo is `404` `unknown repo` and a ticket no source
  knows is `404` `unknown ticket`; a settings or launch failure is
  the generic `500` body with the cause on stderr, never a silent
  `404`. `partial` is true while the forge-fed parts (created time,
  pull discovery, checks) are still filling in the background: a
  cold first view answers instantly from local sources with those
  steps `unknown` instead of blocking, and the next poll answers
  warm. The exception is a ticket no local source knows: that first
  view waits out one synchronous tracker read (never the forge) to
  tell a tracker-only ticket from an unknown one, and still answers
  `partial`. While pull discovery is still unknown, the review, fixes
  and approved steps that depend on it also read `unknown` rather
  than a confident `skipped`. Agent ids render as `worker N` and
  `reviewer rN`; no unit
  name, session path, claim host, absolute path or user name ever
  reaches the wire. Every string goes through the shared
  external-text cleaner, capped at a word boundary with an ellipsis,
  for a reply of about 6 KiB at most.

#### Timeline golden example

A warm in-review ticket (`partial: false`), exactly as
`timeline.build_timeline` answers it; a test asserts the builder
still matches this shape:

```json
{
  "as_of": 1700002500.0,
  "events": [
    {
      "at": 1700000100.0,
      "count": 1,
      "first_at": 1700000100.0,
      "kind": "start",
      "text": "started"
    },
    {
      "at": 1700000500.0,
      "count": 1,
      "first_at": 1700000500.0,
      "kind": "release",
      "text": "claim released"
    },
    {
      "at": 1700000900.0,
      "count": 1,
      "first_at": 1700000900.0,
      "kind": "review",
      "text": "block by reviewer r1, 2 findings"
    },
    {
      "at": 1700001200.0,
      "count": 1,
      "first_at": 1700001200.0,
      "kind": "review",
      "text": "block by reviewer r2, 1 finding"
    }
  ],
  "partial": false,
  "ref": "app#7",
  "schema": 1,
  "steps": [
    {
      "at": 1700000000.0,
      "detail": "open",
      "key": "filed",
      "state": "done",
      "until": 1700000100.0
    },
    {
      "approx": true,
      "at": 1700000100.0,
      "detail": "no wait",
      "key": "ready",
      "state": "done",
      "until": 1700000100.0
    },
    {
      "at": 1700000100.0,
      "detail": "claimed by worker 1",
      "key": "taken",
      "state": "done",
      "until": 1700000100.0
    },
    {
      "at": 1700000100.0,
      "detail": "worker 1 finished (ok)",
      "key": "worker",
      "state": "done",
      "until": 1700000500.0
    },
    {
      "at": 1700000600.0,
      "detail": "pull 12 open",
      "key": "pull",
      "state": "done",
      "until": 1700000900.0
    },
    {
      "at": 1700000900.0,
      "detail": "block by reviewer r2, 1 finding",
      "key": "review",
      "state": "now"
    },
    {
      "at": 1700000900.0,
      "count": 2,
      "detail": "2 review rounds, 2 wanted fixes",
      "key": "fixes",
      "state": "now"
    },
    {
      "at": 1700000900.0,
      "detail": "round 1 of 2: block by reviewer r1, 2 findings",
      "key": "fixes",
      "state": "failed"
    },
    {
      "at": 1700001200.0,
      "detail": "round 2 of 2: block by reviewer r2, 1 finding",
      "key": "fixes",
      "state": "failed"
    },
    {
      "detail": "not required",
      "key": "ui_review",
      "state": "na"
    },
    {
      "approx": true,
      "at": 1700002500.0,
      "detail": "2 pending",
      "key": "checks",
      "state": "now"
    },
    {
      "at": 1700001200.0,
      "detail": "changes wanted by reviewer r2",
      "key": "approved",
      "state": "now"
    },
    {
      "detail": "not merged yet",
      "key": "merged",
      "state": "next"
    },
    {
      "detail": "open",
      "key": "closed",
      "state": "waiting"
    }
  ],
  "title": "Fix the thing",
  "truncated": false
}
```
- `GET /v1/stream?topics=&cursor=`: Server-Sent Events (section 2)
  over the journal, the event queue, and a snapshot generation
  counter. The `events` and `journal` topics follow one project
  (`?project=`); without it only `snapshot` streams.
- `GET /v1/version`: `{api: 1, schema_version: 12}` for change
  detection (section 4).
- `GET /v1/health`: `{ok, host, now, uptime_s, requests_total,
  requests_304, degraded}` where `ok` is false exactly when
  `degraded` (the section names whose last build errored) is
  non-empty, and the counters reset on restart by design (section
  6). The per-section `{"error"}` body inside a `200` response is the
  authoritative degraded-state channel; `/v1/health` is only a
  roll-up of those same errors for polling dashboards, never a second
  verdict.

### The tickets section

One row per open ticket (plus tickets closed today) per project,
sorted by `(project, repo, number)`. The `stage` is one of `queued`,
`blocked`, `working`, `in review`, `fixing`, `shipping` or `merged`,
decided by the one pure function in `tickets` from stored evidence
only: the board row state, its stored `blocked_by` refs resolved
against the stored ticket states, the store claim plus the live
worker-agent rows from the registry, the open or merged linked pull
(relinked offline from the stored pull-request rows), the ticket's
local review records, and the board's Status column. No GitHub call
feeds it: the board store, the registry and the session records are
the whole input. `working` needs the claim plus a live worker
agent: a stored claim with no live worker (a claim a finished
reviewer kept, or any orphaned claim between passes) falls back to
`queued`. A `blocked_by` entry no parser accepts blocks, like the
dispatch gate, and the row shows it verbatim. `round` counts the
ticket's attempt: 0 before any work, else 1 plus the fix rounds the
reviews asked for. `pull` is the open linked pull number (else the
merged one, else null). `since` is epoch seconds of the newest
evidence behind the stage (the claim start, the pull update, the
review time, the close, or the last sync read), null when unknown.
`wait` is the drive's latest recorded wait reason for the ticket,
null when the last pass named none. `board_status` carries the
board's Status text (null when the project maps none) and
`board_matches` is false exactly when that text says something the
evidence does not: a review column with no open pull, a shipping
column with no open pull, a done column with no merge or close, a
claimed column with no claim or pull, or an available column beside
a claim or an open pull. `shipped` stays a done word; `ship` and
`shipping` name work still afloat, so they read against the open
pull instead. Unrecognized wording never accuses: it reads true. A
ticket whose board Status disagrees keeps its evidence stage, so
the drift shows instead of silently winning. Every ticket closed
today reads `merged`, even with no merged pull: the store carries
no close reason, so a duplicate closed today is indistinguishable
from one closed as done. The section errors
(degrading the server, like `drive`) when the store cannot be read;
a missing store file reads as no tickets, and merged tickets older
than today live only in the log.

### The needs-you section

One item per thing only the maintainer can resolve, across every registered
project (no `--project` needed: the section reads every project the
host drives), sorted by kind, then project and ref. Each item carries
`kind` (one of `decision`, `agent-lost`, `agent-failed`, `stuck`,
`pipeline-gave-up`, `ci-failed`, `limit-blocked`, `doctor`), `project` (null for doctor
items, which name no ticket), `ref` (`repo#n`, or the check name for
doctor items), `title`, `why` (the cause in one sentence), `do` (what
to do in one sentence), `since` (epoch seconds behind the item, null
when the cause carries no time: decisions, limit waits and doctor
rows), `link` (the hash route that shows the cause: the ticket
detail `#/t/<repo>/<n>`, the agent pane `#/a/<id>`, or `#/limits` for
limits and doctor rows), and `url` (the ticket's address on the
forge, built by the tracker adapter and cleaned like every external
string; empty on doctor items, which name no ticket, and on items
whose ticket carries no address on file). Decision items also carry
`options` (the parsed `Options:` block as a list of `{number, text,
recommended}`, empty on label-sourced decisions),
`options_problems` (the block's data problems: a skipped line, an
empty option, an extra `(recommended)` marker, options past the
sixth; empty when the block parsed clean; problems ride only emitted
items, so a malformed-only block with no label lists nothing) and
`labels` (the ticket's label names in row order, so the terminal's
answer flow can show the risky-label confirm screen before sending).

The kinds, each from local evidence only, never a GitHub call:

- `decision`: an open ticket with an Options block (an `Options:` line
  followed by numbered options, with a `(recommended)` marker when the
  author names one; the block scans the body, then the comments, and
  the first block yielding an option wins, so a stale body header
  cannot shadow a valid comment block; parsed once by
  `needsyou.parse_options`, which also reads comment bodies for
  callers that pass them, though the snapshot stays offline and
  reads the body only)
  or the needs-decision label. The loop will not
  start it; only the maintainer's answer moves it. A stale
  label-only maintainer answer with no Options block anywhere
  revives as a label-sourced decision past the attention window;
  its reason names the stale answer, since the label is gone.
- `agent-lost`: a stale registry entry (the process is gone, no exit
  recorded). The `why` adds that the ticket is still claimed, so
  nothing else picks it up, when the store holds a claim for it.
- `agent-failed`: a finished entry whose outcome is an error or a
  timeout.
- `stuck`: a ticket row whose time in stage (`since`) passed the
  per-stage constant in `tickets.STUCK_AFTER_S` (two hours for
  `in review`, longer elsewhere). Merged rows never stick; a row with
  no `since` never sticks.
- `pipeline-gave-up`: a `fixing` or `shipping` ticket past four
  pipeline fix rounds while the pipeline row still reads `stuck`,
  with its ticket, pull request and reason. A re-picked-up ticket
  clears (claiming moves the store out of `stuck` while the display
  still reads `fixing`); merged rows never list.
- `ci-failed`: a `shipping` ticket with recorded failed checks and no
  live agent on it. The check state is an explicit input to the
  builder; no host writer records it yet, so the kind stays quiet
  until one lands.
- `limit-blocked`: a ticket the last pass skipped with a skip code
  that names a limit (the daily start cap, the provider allowance
  gate, or an admission verdict). The project and title join through
  the tickets rows; a wait for a ticket with no row stays unlisted.
- `doctor`: one item per `fail` row of the last recorded `korapy
  doctor` run, through the same reader the attention band uses, with
  its detail as `why` and its fix text as `do`.

What never becomes an item: a section that failed to build stays in
its own `{"error"}` body (a broken registry skips the agent kinds, a
broken drive skips the limit kind); a failed doctor read skips the
doctor kind instead of listing it; and a failed quota build is not
reported here at all (quota failures surface in the quota section).

`verdict` carries the counts and one plain sentence for the Home
screen: `needs_you` (the item count), `running` (live agents),
`waiting` (limit-blocked items), `held` (held tickets plus one for a
paused or frozen loop), and `sentence` (for example `2 things need
you (1 running, 1 waiting, 0 held).`, or `Nothing needs you (...)`
when the list is empty). The section errors (degrading the server,
like `tickets`) only when its own inputs are wrong-shaped; missing
inputs skip their kinds instead.

What is NOT served in v1:

- Secrets and tokens: the API token itself, runtime logins, the
  GitHub token, provider API keys. They are read at call time and
  never stored or logged (AGENTS.md), and no endpoint returns them.
- Quota payloads beyond usage numbers: `windows` carry `used_pct`
  and `resets_at` only, as `quotacli.snapshot` already shapes them.
  Reader credentials, raw allowance documents, and failure text beyond
  the recorded error string stay out.
- Session contents by default: no endpoint returns a transcript or a
  prompt file. `tail` returns rendered activity lines, bounded, and a
  full transcript stays a later, explicitly authenticated endpoint,
  not v1.
- Home configs and host internals: no `~/.config` or `~/.omp` paths,
  no process list, no unit control. Stopping, launching, and editing
  settings are writes, and v1 has no writes at all (section 3).
- Anything live: every endpoint reads local files. A tracker outage
  changes nothing except the staleness fields, exactly like the board
  store's offline rule in `00-design.md`.

## 2. Transport: loopback HTTP, polling plus SSE

Decision: `korapy serve` runs a read-only HTTP server on loopback by
default, using only `http.server` and `json` from the standard
library. Two alternatives were considered and rejected:

- A static JSON file written by a timer: it cannot answer `tail`,
  `journal` cursors, or board filters without one file per query, and
  the writer would duplicate the server's read path while adding disk
  writes and a second staleness story. The file is still useful as a
  fallback (any consumer can `GET /v1/snapshot` on a schedule and save
  it), but it is a consumer choice, not the interface.
- A unix socket: browsers cannot speak HTTP over a unix socket, and
  dashboards are often browser pages. HTTP serves both a local page
  and the hub's snapshot push, which reuses the snapshot document
  shape over its own routes (`08-hub-multihost.md`, section 5).

Polling is the base contract: every GET is cheap, cacheable, and
carries its own freshness (`now`, `read_at`/`stale`,
`fetched_at`/confidence), so a dashboard that polls `/v1/snapshot`
every few seconds is correct without any other machinery.
Conditional requests (`ETag` from a snapshot generation counter,
`Last-Modified` from `now`) let polls cost a `304` when nothing
changed.

Live updates use Server-Sent Events at `GET /v1/stream`, not
websockets: the flow is server to client only, `text/event-stream`
needs no new dependency, and `EventSource` reconnects on its own.
The stream carries three event types (`snapshot`, `events`,
`journal`), each with an id the client sends back as `Last-Event-ID`
to resume after a drop. The server emits from its own short poll of
the local stores (the `coordevents.WAIT_POLL_S` pattern: stdlib has no
inotify, so a poll is the mechanism); between polls it sends comment
heartbeats so idle connections stay visibly alive. A consumer that
never opens the stream loses nothing: polling covers every fact.

Discovery: the server binds the fixed default port 8420
(`serve.port`, one constant in `serve.py`), so the dashboard address
is bookmarkable: `http://127.0.0.1:8420/`. Startup prints one line,
`korapy serve: dashboard at URL`, as the machine contract, with the
real bound port (an ephemeral `--port 0` still prints the port the
socket bound). `--port N` overrides `serve.port` for one run;
`--port 0` keeps meaning "pick a free port" and is the way to run a
second instance or a throwaway one. A wildcard bind prints the bind
and names the client address instead of a URL. Port 8420 is
unprivileged, carries no IANA assignment, and sits clear of the
common dev defaults (3000, 5000, 8000, 8080); it is documented, not
registered, and a held port stays exit 2 with the `--port` fix in
the message.

## 3. Security

- Bind address: `--bind` defaults to `127.0.0.1`. A non-loopback
  `--bind` is refused (exit 4) unless both `--allow-remote` is passed
  and a token file exists. Refusing by default follows the test
  guard's line (`tests/suiteguard.py` refuses every non-loopback
  address): loopback is the only address the suite can exercise, and
  production should need an explicit decision to go wider.
- Host rule: on a loopback bind no token is required, so every
  request, on the dashboard shell as well as the API, must carry a
  loopback `Host` (`127.0.0.1`, `localhost` or `::1`, with any port);
  anything else, including a missing or malformed `Host`, answers
  `421` before routing or auth. A DNS rebinding page reaches the
  loopback socket with the attacker's `Host`, so the rule stops it
  before it can read a transcript. A remote bind keeps its token
  rule below and skips this check; the hub enforces the same rule
  on its own loopback binds.
- Token: `<config_dir>/token`, resolved by one helper
  (`paths.api_token_path`, the same "one fact, one place" rule as
  every other path). The file holds one Bearer token. It is read at
  call time, compared in constant time, and never stored or logged;
  like every secret, it is never a setting (`settings.py`:
  "Secrets are never settings"). On a loopback bind no token file is
  needed: the Host rule above is the only gate, and it answers before
  routing or auth. On a non-loopback bind the token is
  required and every request needs `Authorization: Bearer <token>`;
  without it the server answers `401` and logs only the fact of the
  rejection, never the presented value. A token file that exists but
  cannot be read is a configuration error instead (exit 4, section 4),
  on loopback too: failing closed keeps a broken credential from
  reading as no credential.
  This matches the milestone 2 rule korapy already records: host
  plus Bearer token, never the network layer, is the
  authentication.
- Token file permissions: created `0600` when `korapy serve
  --new-token` mints one (the only write the verb ever does, to its
  own file); a token file readable beyond its owner warns on stderr
  and, on a non-loopback bind, refuses to start (exit 4).
- CORS: no `Access-Control-Allow-Origin: *` ever. Default serves
  same-origin only; `--allow-origin ORIGIN` (repeatable, exact match,
  no wildcards) adds named dashboard origins. Preflight answers only
  the origins configured. A preflight (`OPTIONS` carrying `Origin`
  and `Access-Control-Request-Method`) is exempt from the Bearer [REDACTED]:
  it answers `204` with no body, echoing only an exact-match allowed
  origin, so a browser can probe before sending credentials. Any other
  `OPTIONS` request answers under the auth and method rules like every
  other request.
- No writes: v1 registers GET only. Any other method answers `405`,
  unknown paths answer `404`, and neither path executes anything.
  There is no `POST /v1/ack`, no launch, no stop, no settings edit:
  those are later designs with their own auth story. A read-only
  server cannot be tricked into a state change because no code path
  from a request reaches a write.
- Error bodies are minimal (`{"error": text}`): no config paths, no
  token hints, no tracebacks.

## 4. Schema stability and exit codes

- Versioning: the path carries the API major (`/v1/`). The snapshot
  keeps its own `schema_version` field, and `/v1/version` reports
  both (`{api, schema_version}`). A breaking change is a new path
  major; the old major stays until a cutover PR removes it, following
  the one-version rule (AGENTS.md): no side by side dialects beyond
  one migration window.
- Additive-only within a major: new fields and new endpoints may
  appear; existing names keep their types and meaning; nothing is
  renamed or removed. `agents` rows keep null for missing fields,
  never absent keys, per the existing `_agent_row` rule.
- Change detection: a consumer compares `/v1/version` (or the
  `schema_version` inside any snapshot) against what it was built
  for. Unknown fields are ignored by contract; a missing expected
  field means the server is older than the consumer, which must say
  so instead of guessing.
- Exit codes of the verb (a public interface, AGENTS.md): `0` on a
  clean shutdown after `SIGINT`/`SIGTERM`; `4` on a usage or
  configuration error (bad `--bind`/`--port`, a non-loopback bind
  without `--allow-remote` and a token, an unreadable token file, a
  bind error other than a held port such as a bad address or
  permission); `2` when the port cannot be bound because it is already
  in use (`EADDRINUSE`: race lost or already running); `3` only when
  the state dir cannot be read at startup (the `snapshot.py`
  all-failed precedent). A request that finds one section unreadable
  does not move the exit code: the section reads `{"error": ...}`
  inside a `200` document, the snapshot rule that one broken section
  never breaks the rest.

## 5. Multi-host: mergeable without redesign, aggregator not designed

A future aggregator merges several hosts' documents without asking
this API for anything new. What it needs is already in the shapes:

- Identity: every response envelope carries `host` (the value
  `fleet_header.host` carries today) and every agent row keeps its
  host. A later slice may add a stable host id file next to the token
  when hostnames prove unreliable; v1 must not mint identity in two
  places, so it reuses the snapshot's host string and records the
  possible follow-up without building it.
- Time: every document carries `now` (epoch seconds) from the serving
  host, and every reading carries its own `read_at`/`fetched_at`.
  The aggregator never compares timestamps across hosts: staleness is
  computed by the serving host before sending (the `stale` flag, the
  confidence value), and the aggregator displays each host's `now`
  beside its rows so clock skew shows as data instead of corrupting a
  merge. Merge keys are `(host, repo, number)` for agents and claims,
  `(host, provider)` for quota, never bare ticket numbers.
- Cursors: `journal` and `stream` cursors are per host and opaque;
  the aggregator stores one cursor per host. Peer pull in milestone 2
  reuses the same cursor shape for log replication, which is why the
  cursor is opaque from day one rather than a documented index.

Nothing else about aggregation is designed here: no fan-out proxy
and no shared duty split. Claim and merge routes belong to the hub
design in `08-hub-multihost.md`.

## 6. Performance: bounded reads, cached snapshot, honest staleness

- The GitHub budget is never touched by a read, except the one the
  timeline cannot serve any other way. This is structural, not a
  convention: `serve.py` reaches only the local readers (registry,
  board store, journal, events, quota ledger, disk usage) plus
  `launch.tail`, the single resolver for rendered activity lines,
  which the tail endpoint calls with an empty quota pool so a read
  never touches the quota ledger or any other launch machinery. The
  `gh` seam is unreachable from any request handler but the
  timeline's: `serve.py` itself never names the tracker, forge, or
  `gh` seams (a test scans its imports), and only the timeline's
  production readers call them, paced and cached. `/v1/timeline` is
  the exception: the tracker's
  created time, the linked pull, and the head check rollup live
  nowhere local, so the route paces each through the tracker and
  forge seams on the agent class (the verbs' rule) and then caches
  them: the created time forever per ticket, the pull discovery for
  60 seconds per ticket (`PULLS_TTL_S`), the check rollup for 60
  seconds per head SHA (`CHECKS_TTL_S`, the read cache's PR-state
  TTL). A dashboard that polls one open ticket forever costs no new
  GitHub read once the caches land; a cold first view costs no
  GitHub read at all when any local source already knows the ticket,
  answering from local sources with the forge-fed steps `unknown`
  and `partial: true` while one background refresh fills the caches
  for the next poll (when no local source knows it, one tracker read
  tells a missing ticket from an unfetched one). A dashboard that
  polls forever cannot pace-limit the fleet. The `github` section is
  the one place budget numbers appear, and it still makes no call: it
  reads the cache file the seam maintains (`github-budget.json` in
  the state dir, resolved through `paths`), which holds only the
  numbers, never a token, login or header.
- Cost bounds: a snapshot is local file reads plus one SQLite query
  set; `tail` is capped at a server side maximum (`serve.tail_max`,
  default 200 lines: a larger `last` is clamped, not refused);
  `board` pages with `limit` (default 100 rows, maximum 1000) and
  `journal` pages with a `limit` default (100 rows) and maximum; both
  bounds live as module constants in `serve.py` (`BOARD_LIMIT_DEFAULT`,
  `BOARD_LIMIT_MAX`, `JOURNAL_LIMIT_DEFAULT`, `JOURNAL_LIMIT_MAX`),
  not as settings. `timeline` answers at most twelve steps plus one
  sub-row per review round and at most 40 folded events with capped
  strings (about 6 KiB at most), plus `partial` while cold; its only
  GitHub costs are the paced, cached created-time, pull-discovery,
  and head check reads, filled by one background refresh per cold
  ticket and bounded per poll as the budget paragraph above says. The
  stream emits at most one event per store change per
  poll interval. Disk usage reuses `shutil.disk_usage` (no tree
  walk): the API reports filesystem free space, never the reclaim
  plan's directory walk, which stays a CLI cost. Concurrent
  `/v1/stream` connections are bounded (`serve.max_streams`, default
  20: dashboards are few and each stream holds a
  `ThreadingHTTPServer` thread); past the bound the server sheds with
  `503` plus a `Retry-After` header and holds no thread for the
  refused connection. Polling covers every fact, so a shed stream
  loses nothing.
- Caching: the snapshot document is cached in memory with a short
  TTL (`serve.snapshot_ttl_s`, default 2 seconds); every request
  inside the window shares one build. A generation counter bumps on
  each rebuild and feeds `ETag`, so unchanged polls cost a `304`.
  Per endpoint counters (`requests_total`, `requests_304`) are kept
  in memory only and exposed at `GET /v1/health` with uptime; they
  reset on restart by design.
- Staleness is data, not a header the consumer must know: `quota`
  carries `read_at` and `stale` per provider, board rows carry
  `fetched_at` and confidence, the fleet header carries `now`. A
  dashboard shows "as of T" from those fields; the server never
  blocks to refresh anything.

## 7. Test plan: fakes at the existing seams, loopback only

No test runs a real server beyond a loopback ephemeral port, reads a
real state dir, or touches `gh`, systemd, or the network.
`tests/suiteguard.py` refuses every non-loopback address and records
any attempt, so the suite binds `127.0.0.1` port `0` and speaks to it
with `http.client` or raw sockets in-process. The design fits that
line on purpose: nothing in v1 needs another address.

New `tests/test_serve.py` (temp state, config, and session dirs; the
production seams take injected roots exactly like `snapshot.build`
takes injected views):

- Routes: each endpoint returns the document its builder returns,
  byte for byte where JSON is exact (`/v1/snapshot` equals
  `snapshot.build` output for the same inputs). Unknown paths are
  `404`, other methods are `405`, both with no side effects (a
  counter fake proves nothing was written).
- Snapshot failure rule: one broken section reads `{"error": ...}`
  inside a `200`; all broken is still `200` with every section
  errored (the CLI maps all-failed to exit 3, but an HTTP server has
  no exit per request; the `/v1/health` body reports the degraded
  state instead of hiding it).
- Tail bounds: `last` above the maximum is clamped; a missing ticket
  is `404`; output equals `launch.tail` rendering for the same
  session file.
- Timeline shape: the pure builder answers the twelve steps in fixed
  order with valid states, capped details, and at most 40 folded
  events for faked sources covering a running worker with no pull, a
  review with two fix rounds, a merged ticket, a held ticket, a never
  started ticket, and a closed-not-merged ticket; repeats fold with
  counts, a missing journal reads empty, a 5,000-row journal stays
  small, and a privacy scan finds no unit name, session path, claim
  host, agent id, absolute path, or user name in the payload. The
  route answers `400` for a missing or bad number and the usual
  `404` for an unknown repo or a ticket no source knows; the tracker
  and forge seams are fakes, so no test spends a GitHub call, and
  the production readers degrade to unknown instead of failing; a
  slow-forge fake proves the cold view answers `partial` without
  touching it, and the docs carry a golden example the builder test
  pins. The import-closure tests still pass unchanged, and `serve.py`
  itself
  still names no tracker, forge, or `gh` seam.
- Board freshness: `max_age` honored, `fetched_at` and confidence
  visible; one test pins rows near the `max_age` boundary and asserts
  every per-row `item()` call in one listing received the same `now`
  (a fake store or clock records the values); journal pagination returns
  a continuous log across the live file boundary using canned archives.
- Security: a non-loopback bind without `--allow-remote` or without
  a token file refuses before listening (exit 4, asserted on the
  parser/validator, not by binding); with a token required, a missing
  or wrong Bearer is `401` and the presented value never appears in
  logs (asserted with a capturing log handler, and a token-required
  bind skips the Host check); a foreign, missing or malformed `Host`
  on a loopback bind is `421` before routing or auth, on the
  dashboard shell as well as the API (asserted with raw loopback
  sockets carrying a rebinding `Host`, on GET and OPTIONS, for
  `/v1/peek` and `/v1/snapshot`); `--allow-origin` echoes only
  configured origins, never `*`.
- Stream: an SSE response parses as `text/event-stream`, carries ids,
  and resumes from `Last-Event-ID` with no gaps against a canned
  journal; heartbeats arrive within the idle timeout; past
  `serve.max_streams` concurrent streams the next connection gets
  `503` plus `Retry-After` and holds no thread once refused (asserted
  by opening the bound plus one against a small test bound, then
  asserting the live-stream count returns to baseline within a
  timeout: under `ThreadingHTTPServer` a thread is spawned before the
  handler runs, so the test must never assert the count at the instant
  of refusal).
- Import closure: a test walks the transitive closure of `serve.py`
  through every `korapy` import edge and fails on `hub` or `forge`,
  and asserts the `(module, seam)` bindings to `subprocess` or
  `socket` across that closure equal an explicit allowlist, one
  one-line reason per entry (hostname reads, the loopback bind
  family, the client-close probe, and the subprocess seams other
  verbs call), so a new edge fails the test. Binding a module at
  import time is not calling it: the handler tests inject fakes at
  every reader seam, and `suiteguard.py` refuses any live call the
  fakes miss.
- Exit codes: startup failures map through the same validator the
  verb calls: bad flags to 4, bad token perms to 4, unreadable state
  dir to 3, a held loopback port (`EADDRINUSE` via a held loopback
  socket) to 2, and other bind errors (bad address, permission) to 4.
  UNVERIFIED
  until run: behavior under a real browser `EventSource` client and
  under concurrent dashboard polls; both are safe to learn with
  loopback tools and need no model, network, or account.

## 8. Implementation tickets

Each is one agent of work with its own tests; none changes a public
interface beyond adding `korapy serve` and its settings. Order
matters: each ticket builds on the previous one's tests.

- S1: routes and the snapshot. Build `serve.py` with the request
  router, `GET /v1/snapshot` from `snapshot.build`, `/v1/version`,
  `/v1/health`, the JSON error shape, and the `405`/`404` rules.
  Acceptance: the route, snapshot-equality, and import-closure tests
  pass; `korapy snapshot --json` output unchanged; `make check`
  green.
- S2: settings, bind rules, and the verb. Register `serve.bind`
  (default `127.0.0.1`), `serve.port` (default `8420`), `serve origins`
  (default empty), `serve.snapshot_ttl_s`, `serve.tail_max`,
  `serve.max_streams`; add
  `paths.api_token_path`; wire `korapy serve [--bind] [--port]
  [--allow-remote] [--allow-origin] [--new-token]` through the CLI
  with the section 3 refusal order and the section 4 exit codes.
  Acceptance: the bind/token/CORS tests pass; the token is read at
  call time and appears in no log or setting; `make check` green.
- S3: filtered views. Add `/v1/agents`, `/v1/quota`, `/v1/capacity`,
  `/v1/disks`, `/v1/board`, `/v1/tail` with limits and clamps.
  Acceptance: each view equals its builder's output for the same
  inputs; tail clamps and `404`s; board shows confidence and
  `fetched_at`, and captures one `now` per request shared by every
  per-row freshness call (tested with rows near the `max_age`
  boundary); `make check` green.
- S4: events, journal, and the stream. Add `/v1/events`,
  `/v1/journal` (live plus archives, opaque cursors), and `/v1/stream`
  with ids, resume, and heartbeats. Acceptance: the pagination,
  continuity, SSE, and stream-shedding (`503` plus `Retry-After` past
  `serve.max_streams`) tests pass, with the shedding test asserting
  the stream count returns to baseline within a timeout rather than
  at the instant of refusal (no custom accept path: the bound is
  enforced in the handler, and the test allows for the thread that
  `ThreadingHTTPServer` spawns before the handler runs); polling alone
  still covers every fact; `make check` green.
- S5: caching and health. Add the snapshot TTL cache, the generation
  counter with `ETag`/`304`, and the in-memory request counters in
  `/v1/health`. Acceptance: repeated polls within the TTL share one
  build (asserted with a counting builder fake); `304` on matching
  `ETag`; `make check` green.
- S6: takeoff. Full suite with `TEST=1`, `make check`, and the takeoff
  ritual on a branch, then review. Acceptance: green gates and a
  review record; a README Commands row for `korapy serve` (a new
  user-visible verb, so README freshness applies), with the reason
  recorded in the PR body.
- S7: ticket timeline. Add `GET /v1/timeline` from `timeline.build_timeline`
  over plain data with fakes for the tracker, registry, review
  records, journal and pull info, plus the paced, cached production
  readers and the created/opened stamps on the tracker and forge
  items. Acceptance: the pure-builder, fold, size-bound, privacy,
  route-error, and production-reader tests pass with fakes at every
  seam; the import-closure tests pass unchanged; `make check` green.
