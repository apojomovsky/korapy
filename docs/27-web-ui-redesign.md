# 27: the web UI redesign (research, vocabulary, mockups, tickets)

Status: design, awaiting maintainer approval. No product code ships
with this doc. It replaces the screen design of `12-web-dashboard.md`
(sections 2 and 9) and keeps everything else that doc decided: the
stack (plain HTML, CSS and ES modules, no build), serving, the token
rules, the content-security-policy, text nodes only, read-only.

The maintainer runs the dashboard daily and reports that the current
UI is "so bad that I get confused". This doc finds out why, fixes the
words first, then the screens, and breaks the work into tickets that
each ship alone behind one migration route.

Evidence conventions: "live" observations come from the read-only
dashboard of a real host and are described in generic words only;
the screenshots committed here are rendered from
`docs/assets/dashboard-fixture.json` (current UI) or from the static
mockups (proposal), so no real project, account or host appears.

## 1. The confusions

Screenshots of the current UI, rendered from the fixture:

- `docs/assets/ui-redesign/current-home-desktop.png`
- `docs/assets/ui-redesign/current-agent-desktop.png`
- `docs/assets/ui-redesign/current-home-phone.png`

Twelve concrete confusions, each with the screen, what it shows, and
why a person misreads it.

| # | Screen | What it shows | Why it misleads |
| --- | --- | --- | --- |
| C1 | Overview, "Needs you" band | On the live host the band, in its loudest yellow, holds one line: "the attention state could not be read". The cause is a configuration error (the attention section is built for one project and the server has none). | The loudest box on the screen carries a server fault, not a human task. A person reads "something needs me" and finds nothing to do. Errors and needs-you items share one channel. |
| C2 | Overview, strip versus cards | The strip says "Loop running, last pass 4m ago"; the Dispatch loop card says "running: a pass holds the lock" and "Last result: not recorded yet"; the Plan card says "3 slots free, start next pass"; Capacity says "Agents running 1 of 8 allowed". Four places, four phrasings of one fact. | Each panel tells a fragment; none tells the story ("the loop is fine, it will start 3 more in 31 s"). The reader has to join them. |
| C3 | Overview, CPU and Disk cards | CPU: "0.89 per core", bar at 89% labelled "89%, low" in amber. Disk: "29.9 GB free", bar at 82% labelled "82%, low". | "low" means "low headroom" but reads as "low usage". 89% of what? The bar is load per core, not CPU busy. The amber colour says warning while the word says low. |
| C4 | Overview, agents table, state column | One column mixes liveness ("stalled", "stale") with work kind ("review", "working", "testing"). The agent detail heading reads "repo-a#41 stale" and the body "stale/stalled". | Two state machines in one pill. "review" in green looks like a ticket stage; it is a guess from the activity text. "stale" and "stalled" differ by two letters and mean different things. |
| C5 | Overview, agents table, role column | Live: a reviewer row shows role "-" and lands under "no project (1 active)". | The same agent kind appears as "reviewer", "-", or nothing, and a reviewer of a known ticket is filed under "no project". |
| C6 | Board view | Rows sorted oldest first, so the first page is closed tickets from weeks ago; labels list priority twice ("priority:normal, priority:normal"); each row ends with "unheld", "confirmed, stale"; the strip above says "starting". | The board answers no question. "confirmed, stale" is a contradiction to a reader; "unheld" is noise; the board's own Status column ("In review" with no pull request was observed by the maintainer) is shown without saying where it came from. |
| C7 | Agent detail | Every field on its own paragraph ("id: agent-a9", "profile: default"), then "copy link", then the peek. The strip says "starting". | No hierarchy: the one line that matters (what it is doing, for how long, why it is quiet) has the same weight as the profile name. |
| C8 | Top bar versus content | Fixture render: the top bar says "live just now" while the footer says "server time 22d ago" and the agents read "running for 22d" although they started 50 minutes before the snapshot. | Ages are computed against the browser clock, and "live" describes the fetch, not the data. A page that shows old numbers as current is the one failure doc 12 said this UI must never have. |
| C9 | Quota card | "resets 19:42 local, due now" on a window at 42%; a stale provider shows "88%, stale" and a separate "mark until resets ... due now"; the strip says "Quota fresh" or "Quota stale: provider-b" with no number. | The reader cannot tell whether new starts are blocked, which is the only question quota answers. |
| C10 | Log view | "All" is preselected and shows "Choose a project to see its log." | The default state of a whole view is empty. The person must know the log is per project. |
| C11 | Overview, layout | Seven cards of equal weight (Plan, CPU, Memory, Disk, Quota, Capacity, Dispatch loop) under a long agents table, plus three filter controls (project select, text filter, sort) above the table; the Log view uses chips for the same project filter. | No first screen. Nothing says "all is fine" in one line; limits sit below the fold; the same control has two shapes. |
| C12 | Everywhere | The words "claimed", "worker", "agent", "active", "live", "running" are used for overlapping things; the board says "held" for a hold label, the strip says "paused" for the loop. No screen answers "why is ticket N stuck", and the model an agent runs is shown only in the detail (and is null on most live rows). | The vocabulary is the source of most confusion: the same thing has several names and one name means several things. |

## 2. The vocabulary

Every word below has exactly one meaning in the UI, in the code that
renders it, and in the API field it comes from. A test (section 7)
asserts that the UI's word table and the server's enums match.

| Word | Means | Comes from |
| --- | --- | --- |
| **project** | One registered korapy project (its config, its tracker, its share). Shown with its mode: issue mode or board mode. | `agents[].project`, `capacity.by_project`, `GET /v1/projects` |
| **ticket** | One issue in a project's tracker, written `repo#n` with the short repo name. Never "card", never "item". | `agents[].repo`/`number`, board rows |
| **stage** | Where a ticket is in the pipeline, one of the seven stages below. Derived by the server from evidence, never copied from the board's Status column. | new `tickets[].stage` (gap G1) |
| **agent** | One runtime process working on one ticket in one role. "worker" and "reviewer" are roles of an agent, never synonyms for it. "claimed" is not shown as a word: a claim is evidence behind a stage. | `agents[]` |
| **role** | `worker` (writes the change, or the fixes of a round) or `reviewer` (reviews a round). Never blank: a missing role is a data gap, shown as "role not recorded". | `agents[].role` (gap G4) |
| **status** (of an agent) | `running` (output within the quiet threshold), `quiet` (running, no output for N min), `lost` (process gone, no exit recorded), `failed` (exited with an error or timed out), `ended` (exited cleanly). Five words, each with its own glyph. | `agents[].state` plus `derived` |
| **activity** | The one-line "what it is doing now" text of an agent. | `agents[].doing` |
| **needs you** | Something only the human can resolve, with one sentence of what to do. Never a server error, never information. | new `needs_you` section (gap G2) |
| **blocked** | A ticket that waits on another ticket (`blocked by #N`). Only tickets are blocked. | `Depends on` lines (gap G1) |
| **waiting** | A ticket the loop would start but a limit said no (slots, allowance, GitHub budget, day starts, area lock). Always names the limit. | `plan.waits`, `drive.waits` |
| **held** | Stopped on purpose by a person: a hold label on a ticket, a pause or freeze of the loop. Always names who set it, when and why if recorded. | `drive.paused`, `drive.frozen`, hold labels (gap G6) |
| **limit** | Any allowance or cap that can make work wait: provider allowance, GitHub request budget, agent slots, daily starts, host CPU and memory, disk. | `quota`, `capacity`, `resources`, `disk`, `drive`, gap G3 |
| **focus** | The project's declared top-priority ticket and its dependency chain, with how many links are merged. | gap G5 (feature being designed) |
| **old data** | A reading older than its freshness bound. Applied to data only (quota readings, board rows, the snapshot itself), never to an agent. Replaces "stale" in all UI text. | `quota.providers[].stale`, board `fresh` |

Retired words: "stale" for agents (now `lost`), "stalled" (now
`quiet`), "active" (now `running`), "live" (now "data as of"),
"unheld", "confirmed" (board confidence moves to a tooltip), "claimed".

### The stage model of a ticket

```
            +---------> blocked by #N ---+
            |                            v
 queued ----+-------------------------> working ---> in review ---> shipping ---> merged
   ^                                      ^            |
   |                                      +-- fixing <-+  (round n: fixes sent back)
   +-- waiting (a limit said no; a flag on queued, not a stage)
```

| Stage | Entered when | Evidence the server uses |
| --- | --- | --- |
| queued | open, eligible, no agent, no pull request | board row open, no claim, no open pull request |
| blocked | an open `Depends on #N` ticket exists | parsed dependency lines, state of #N |
| working | a worker agent holds the claim and no pull request is open | claim plus worker agent row |
| in review | a pull request is open and the latest round has no verdict | linked open pull request, review records |
| fixing | the latest review sent fixes back; round n | review record verdict "changes", round counter |
| shipping | the review passed; checks and merge are pending | approved record, merge path state, check state |
| merged | the pull request merged (or the ticket closed as done) | closed state plus merged pull request |

Overlays on any stage, never stages themselves: `needs you` (a
question or a failure), `held`, `waiting (limit)`, and the time in
stage ("in review for 9 h, usual under 2 h"). A ticket closed without
a merge leaves the pipeline and appears only in the log.

## 3. Information architecture

Four top-level views, one home.

1. **Home** `#/`: is everything fine, what is running, what needs me.
2. **Tickets** `#/tickets`: the pipeline per project, the focus chain, and a ticket detail that answers "why is it stuck".
3. **Limits** `#/limits`: every allowance and cap with a "so what", and everything held or waiting.
4. **Log** `#/log`: what happened, merged across projects: shipped tickets, journal entries, resolved needs-you items.

The agent detail is a pane, not a view: a right-hand pane on wide
screens and a full-screen sheet on phones, reachable from any agent
row or ticket card. The hub's Hosts list becomes a host filter in the
top bar in hub mode (one host or all), not a fifth view.

### Home, desktop

```
+--------------------------------------------------------------------------------+
| korapy  [Home] Tickets Limits Log        ? keys  : go to     data as of 19:42  |
+--------------------------------------------------------------------------------+
| <> 3 need you   * 3 agents running   v limits fine   v loop running, next 3 min|
+----------------------------------------------------+---------------------------+
| NEEDS YOU (3)                                      | repo-a#42 reviewer  * run |
| <> Decision: repo-a#38 asks you to choose ...  [>] | Dashboard: one verdict    |
|    why: Options block, asked 3 h ago               | Doing  reviewing round 2  |
|    do:  answer on the ticket                       | Stage  in review, round 2 |
| x  Agent lost: repo-a#44 worker, 25 min ago  [why] | For    18 min, out 40 s   |
| ^  Stuck: repo-b#12 in review 9 h            [why] | Model  model-m1           |
+----------------------------------------------------+ [pause] [ticket] [link]   |
| RUNNING NOW (3 running, 1 lost)                    | +-----------------------+ |
| status     ticket            doing          for  m | | 19:41 tests pass      | |
| * running  repo-a#42 rev     reviewing r2   18m m1 | | 19:42 finding: ...    | |
| * running  repo-b#7  wrk     test suite     41m m2 | +-----------------------+ |
| o quiet16m repo-a#41 wrk     waiting on CI  50m m1 | SHIPPED RECENTLY          |
| x lost     repo-a#44 wrk     last: tests   25m ago | v repo-a#36 1 h, 2 rounds |
| 7 ended today (show)                               | v repo-b#5  3 h, 1 round  |
+----------------------------------------------------+                           |
| PIPELINE   queued blocked working review fix ship merged-today                 |
| proj-a       4     2 #30   3 (1x)    1     0    1     3                        |
| proj-b       6     0       1        1 9h   1 r2 0     1                        |
+----------------------------------------------------+                           |
| LIMITS (tightest of each kind)                                                 |
| Provider allowance  provider-a 42% weekly, resets Thu 21:00     [====------]   |
| GitHub requests     1,240 of 5,000 left, resets 20:10           [=======---]   |
| Agent slots         3 of 6; daily starts 4 of 50                [=====-----]   |
+--------------------------------------------------------------------------------+
```

Rules: the verdict line is one sentence built by the server (gap G2)
and always present. The Needs you block is the only coloured fill on
the page; when it is empty it collapses to one green line ("Nothing
needs you. Last item resolved 2 h ago.") so it is loud when it matters
and silent most of the time. Running now lists agents that are
running, quiet, lost or failed; ended agents fold into one line.
Server errors (a section that failed to build) never enter Needs you;
they show as a thin grey "data problem" line under the verdict naming
the section and the fix, and in Limits.

### Home, phone (390 px)

```
+------------------------------+
| korapy        as of 19:42 8s |
| <> 3 need you  * 3 running   |
| v limits fine  v loop ok     |
+------------------------------+
| NEEDS YOU (3)                |
| <> Decision: repo-a#38 ...   |
|    answer on the ticket      |
|    open #38 >                |
| x  Agent lost: repo-a#44 ... |
|    why? >                    |
+------------------------------+
| RUNNING NOW                  |
| * repo-a#42 reviewer   18m   |
|   reviewing round 2 ...      |
| o repo-a#41 worker quiet 16m |
|   waiting on CI              |
+------------------------------+
| PIPELINE (per project, 4x2)  |
| LIMITS (one line each)       |
+------------------------------+
| [Home] Tickets Limits  Log   |
+------------------------------+
```

### Agent detail with peek

Desktop: the right pane of Home and Tickets (above). Phone: a sheet
over the current view, with a back button, the facts block (doing,
stage, running for and last output, model, runtime and profile,
project), three buttons (pause peek, open ticket, copy link) and the
peek pane filling the rest of the screen. Peek is `GET /v1/peek`
(50 lines, 32 KiB, already bounded) polled every 3 s while the pane
is open and visible, never otherwise; a missing session says so in
words. Deep link: `#/a/<agent-id>`; on a cold load an unknown id says
"this agent is no longer listed" and links its ticket if known.

```
+------------------------------+
| < back   repo-a#42  * running|
| Dashboard: one verdict line  |
| Doing   reviewing round 2    |
| Stage   in review, round 2   |
| For     18 min, out 40 s ago |
| Model   model-m1, runtime-x  |
| [pause] [ticket] [copy link] |
| +--------------------------+ |
| | 19:41:30 tests pass      | |
| | 19:42:08 finding: ...    | |
| +--------------------------+ |
+------------------------------+
```

### Tickets (pipeline) view

Desktop: a focus band on top, then one swim lane per project with
seven stage columns (queued, blocked, working, in review, fixing,
shipping, merged today); a selected ticket opens the ticket detail in
the right pane. Phone: one project at a time (a project switcher at
the top), stages as collapsible lists in pipeline order, empty stages
folded into one line ("blocked 0, shipping 0").

```
+--------------------------------------------------------------------------------+
| Focus: repo-a#30  v#26 -> v#27 -> *#28 working -> o#29 blocked -> o#30  2 of 5  |
+--------------------------------------------------------------+-----------------+
| proj-a  issue mode, 11 open                                  | repo-b#12       |
| QUEUED 4 | BLOCKED 2 | WORKING 3 | REVIEW 1 | FIX 0 | SHIP 1 | in review 9 h   |
| #45      | #29 by#28 | #28 *     | #42 r2   |       | #40    | WHY IT WAITS:   |
| #46 wait | #30 by#29 | #41 o16m  |          |       |        | review slot held|
|          |           | #44 x     |          |       |        | by #9 (round 2) |
| proj-b  board mode, 9 open                                   | Timeline        |
| #14      |           | #7 *      | #12 ^9h  | #9 r2 |        | 10:20 worker    |
+--------------------------------------------------------------+ 10:51 PR #88    |
                                                               | 10:52 waits ... |
                                                               +-----------------+
```

The ticket detail (`#/t/<repo>/<n>`) is the answer to "why is ticket
N stuck": a one-sentence **answer** built by the server from the
stage, the overlays and the latest wait reason; the facts (pull
request, rounds, claim, board Status with "matches" or "differs");
and a timeline of stage changes and waits from the journal. When the
board's Status column disagrees with the derived stage (the "In
review with no pull request" confusion), the detail says "board says
In review, evidence says working" so the drift is visible instead of
silently shown.

### Limits view

Six cards in a two-column grid (one column on phones), each with a
title, one line of what it is, the numbers with a thin meter, and a
**so what** sentence: provider allowance (per provider and window,
the stop line as a tick, reset time and wait, reading age, old data
in words), GitHub request budget (remaining of limit per bucket,
reset, pacing state), slots and host (agent slots, daily starts, CPU
busy, memory used, per-project shares, reserved share as a tick),
disk (per path, free of total), held and paused (loop state, held
tickets with who and why, area locks), and waiting on a limit (the
tickets the last pass skipped and the limit that said no; empty most
of the time).

```
+---------------------------------------+---------------------------------------+
| AGENT PROVIDER ALLOWANCE              | GITHUB REQUEST BUDGET                 |
| provider-a weekly [====|-----] 42%    | 1,240 of 5,000 left                   |
|   resets Thu 21:00, in 3 d; read 40 s | REST    [==-------] resets 20:10      |
| provider-b daily  [========|-] 88%?   | GraphQL [======---] resets 20:25      |
|   old data (22 d): treated as unknown | so what: pacing normal, lasts to reset|
| so what: new starts use provider-a    |                                       |
+---------------------------------------+---------------------------------------+
| SLOTS AND HOST                        | DISK                                  |
| HELD AND PAUSED                       | WAITING ON A LIMIT  (v nothing waits) |
+---------------------------------------+---------------------------------------+
```

### Interaction

- **Two clicks from alert to cause.** Every Needs you item links to
  the ticket detail (one click), whose answer sentence names the
  cause and links it (the blocking ticket, the limit card, the agent
  pane): the second click.
- **Keys** (all optional, all also clickable, shown by `?`): `g h`,
  `g t`, `g l`, `g o` switch views; `j`/`k` move the selection in the
  current list; `Enter` opens it; `p` opens or closes the peek of the
  selected agent; `n` jumps to the first Needs you item; `/` filters
  the current list by text; `:` opens the go-to palette; `Esc`
  closes the pane or palette. Keys are ignored while an input has
  focus.
- **Go-to palette** (`:` or the "go to" button): type `42` or
  `repo-a#42` to open that ticket, an agent id to open its pane, or a
  view name. A bare number that matches tickets in several repos
  lists them instead of guessing.
- **Deep links** (hash routes, as doc 12): `#/`, `#/tickets`,
  `#/tickets?project=proj-a`, `#/t/42`, `#/t/repo-a/42`,
  `#/a/<agent-id>`, `#/limits`, `#/log`. Unknown routes land on Home
  with a notice.
- **Freshness.** The top bar shows "data as of HH:MM:SS, N s old",
  computed from the snapshot's own `now`, never the browser clock; all
  ages on the page use the same `now`. When a poll fails the line
  turns into "cannot reach the server; showing data from 3 min ago",
  and the page greys out.

## 4. Visual system

- **Type.** The system UI stack, one monospace stack for peek and
  timestamps. Five sizes: 12, 14, 16, 20, 28 px (as rem). Body 16 px
  on phones, table text 14 px. Weight 600 for headings and status
  words, 700 only for big numbers.
- **Spacing.** A 4 px base: 4, 8, 12, 16, 24, 32. Cards use 16 px
  padding and 24 px gaps. One radius (6 px).
- **Colour.** Neutrals for almost everything; colour carries meaning
  only. Five meaning colours, each with a light and a dark value and a
  tinted background: ok (green), waiting or warning (amber), problem
  (red), needs you (violet, used nowhere else), link and focus
  (blue). The values are the custom properties in
  `docs/assets/ui-redesign/mockup.css`. Text colours meet WCAG AA
  (4.5:1) on their surface in both themes.
- **Never colour alone.** Every status is a glyph plus a word:
  `● running`, `◐ quiet`, `✕ lost` / `✕ failed`, `○ ended`,
  `‖ held`, `◆ needs you`, `✓ ok`, `▲ warning`. Glyphs are plain
  Unicode in CSS `content`, so there is no icon font and no image.
- **Dark and light.** `prefers-color-scheme` only, no toggle in the
  first version; both themes are designed, not inverted.
- **Density.** Comfortable on phones (44 px targets, one column),
  compact on desktop (tables at 14 px, two columns: content and the
  pane). One breakpoint at 760 px.
- **Meters.** Thin inline SVG bars with widths as SVG attributes
  (CSP-safe, as doc 12 decided), a tick for a reserved share or a stop
  line, and the number in words beside it: a bar never stands alone.
- **Accessibility.** Landmarks per view, one `h1` per view, the
  verdict as a `role="status"` region, the Needs you list as an
  ordered list, focus rings always visible, the selected row marked
  with `aria-selected` and a bar, not colour alone, polling updates
  never steal focus, `prefers-reduced-motion` respected (there is no
  animation to reduce), every glyph paired with a word so screen
  readers hear the word.
- **CSP.** The mockups use no inline style, no style attribute and no
  script, so they would pass the shipped policy
  (`default-src 'self'; style-src 'self'; script-src 'self'`)
  unchanged; the build keeps the same rule, and data still reaches
  the DOM as text nodes only.

## 5. The mockups

Three static pages under `docs/assets/ui-redesign/`, sharing
`mockup.css`, with generic illustrative data (richer than the fixture,
because the fixture lacks the stage, needs-you and budget data the
redesign proposes; section 6):

| Page | Shows | Screenshots |
| --- | --- | --- |
| `home.html` | verdict, Needs you, Running now, pipeline summary, limits, peek pane, shipped recently | `home-desktop.png`, `home-phone.png`, `home-desktop-dark.png`, `home-phone-dark.png` |
| `tickets.html` | focus chain, two projects (issue mode and board mode) by stage, ticket detail answering "why is it stuck" | `tickets-desktop.png`, `tickets-phone.png` |
| `limits.html` | provider allowance, GitHub budget, slots and host, disk, held and paused, waiting on a limit | `limits-desktop.png`, `limits-phone.png` |

To open them: open `docs/assets/ui-redesign/home.html` in a browser
from a checkout (they work from `file://`; no server, no script). To
see the dark theme, switch the system or browser to dark. To redo a
screenshot: `chromium --headless=new --window-size=1440,1300
--screenshot=home-desktop.png home.html` (390x844 for the phone,
`--force-dark-mode --blink-settings=preferredColorScheme=0` for dark).

## 6. Data gaps

What the redesign needs that the snapshot and the API do not provide
today, with the smallest additive change. All are additive snapshot
sections or fields under the schema rules of doc 05 (a version bump
for new sections, no change to existing fields), each a separate
ticket, each updating `docs/assets/dashboard-fixture.json` so the UI
tickets can test against it.

| Gap | Needed for | Today | Smallest addition |
| --- | --- | --- | --- |
| G1 stage per ticket | Tickets view, pipeline summary, the stage line in the agent pane | Board rows carry `state`, `status` (the board column) and `claim`; agents carry `derived`, a guess from activity text. No stage, no round, no blocker. | A `tickets` snapshot section per project: `{repo, number, title, project, stage, round, blocked_by[], pull, since, wait, board_status, board_matches}` for open tickets plus merged-today, derived by one pure function over board rows, claims, review records and `Depends on` lines. |
| G2 needs-you list and verdict | Home Needs you block, verdict line | `attention` is built for one project (live: `"error": "no project"`), mixes doctor rows in, and has no stuck, lost-agent or failed-CI kinds. | A `needs_you` section across every registered project: `{kind, ref, title, why, do, since, link}` with kinds `decision`, `agent-lost`, `agent-failed`, `stuck`, `ci-failed`, `limit-blocked`, `doctor`; plus `verdict` (counts and the one sentence). Server errors stay in their section's `{"error"}` body, never here. |
| G3 GitHub request budget | Limits view, home limits line | No section: the pacer's knowledge of the budget is not exported. | A `github` section from the last recorded rate-limit reading of the one `gh` seam: `{buckets: {rest, graphql}: {remaining, limit, resets_at}, read_at, pacing}`. No new GitHub call; the reading is recorded where the seam already sees the headers. |
| G4 agent facts | Running now model column, role, ticket title | `model` is null on most live rows; `role` is null for reviewers launched by some paths; no ticket title. | Fill `model` and `role` at launch in the registry entry (the launcher knows both), and add `title` to agent rows from the board store. |
| G5 focus | Focus band | Does not exist; the focus feature is being designed. | A `focus` section per project: `{ticket, chain: [{number, stage}], merged, total}`. The UI hides the band until the section exists. |
| G6 holds | Held and paused card | `drive.paused` and `drive.frozen` exist; hold labels and area locks are not in the snapshot. | A `holds` section: `{loop: {paused, frozen, reason, since}, tickets: [{ref, by, since, reason}], area_locks: [{area, holder}]}`. |
| G7 recent activity across projects | Shipped recently, Log view | `GET /v1/journal` and `/v1/events` need one `?project=`; there is no merged feed. | `GET /v1/activity?since=&limit=`: journal and resolved events of every registered project, newest first, each tagged with its project, plus a `shipped` list (merged tickets with rounds). |

Not a data gap but a client fix: ages must use the snapshot `now`
(C8). Stuck thresholds ("usual under 2 h") start as one constant per
stage in the `tickets` builder; learning them from history is out of
scope.

## 7. Testing approach

The rule that keeps this testable without a JavaScript runner: **the
server decides, the browser draws.** Stages, the needs-you list, the
verdict sentence, the "why it waits" answer and every "so what"
sentence are pure Python functions over plain data, unit-tested with
`unittest` like `dashboard.agent_state` and `plan_projection` are
today. The JavaScript formats and places text; it holds no decision.

- **Builder tests** (one module per gap): canned board rows, claims,
  review records and journal entries in, the section out; each stage
  transition, each needs-you kind, each "why" sentence, two tickets
  with the same number in two repos, two agents on one ticket.
- **Contract tests** in the style of `tests/test_web_overview.py`:
  the real server on a loopback port over the fixture, asserting every
  field each new view reads exists with the right type and
  nullability.
- **Fixture tests:** `docs/assets/dashboard-fixture.json` gains the
  new sections; a test asserts it validates against the builders'
  shapes, so the fixture cannot rot.
- **Source discipline tests** (as `tests/test_webui.py` does): no
  `innerHTML`, no `style=` attribute and no inline script in the new
  files; every file in the asset table; the CSP header on every new
  route; the UI word table (`words.js`) parsed and compared with the
  Python enums for stages, statuses and needs-you kinds (one fact, one
  place).
- **Smoke checklist** per view ticket: render over the fixture with
  `korapy serve --snapshot-file`, screenshot desktop, phone and dark,
  attach to the PR. No live GitHub, no live host.

## 8. Migration plan

One UI at a time, per the cutover rule.

1. **Build alongside.** The new UI lives in `src/korapy/web/next/`
   and is served at `/next` (document) and `/ui/next/<name>`
   (assets), through the same asset table and headers. The old UI at
   `/` is untouched; each new view ticket says "keep the old UI
   working until the switch ticket".
2. **Switch when it passes.** The switch ticket requires every view
   ticket merged, the smoke checklist passed on desktop, phone, dark
   and light, and a week of the maintainer using `/next` daily. Then
   `/` serves the new UI.
3. **Delete the old code in the same PR as the switch.** The old
   `index.html`, `app.js`, `views.js`, `app.css` and their tests go;
   `/next` stays one release as a redirect-free alias (it simply
   serves the same files) and is removed by the next ticket that
   touches the asset table. No two UIs after the switch.

Doc 12 stays as the record of the stack, serving and auth decisions;
its sections 2 and 9 are marked superseded by this doc in the switch
PR.

## 9. Ticket breakdown

In order. Each ticket depends on this spec's ticket and on the
earlier tickets named; API tickets ship independently of the views
and are useful to the TUI and the CLI as well.

| # | Title | Depends on | Section |
| --- | --- | --- | --- |
| T1 (#843) | `feat(web): new UI shell at /next with tokens, routes and words` | spec | 3, 4, 8 |
| T2 (#844) | `feat(api): ticket stage per ticket in the snapshot` | spec | 2, 6 G1 |
| T3 (#845) | `feat(api): needs-you list and verdict across projects` | T2 | 6 G2 |
| T4 (#846) | `feat(api): GitHub request budget section` | spec | 6 G3 |
| T5 (#847) | `feat(api): agent rows always carry model, role and title` | spec | 6 G4 |
| T6 (#848) | `feat(api): holds section for paused, frozen, held and locked` | spec | 6 G6 |
| T7 (#849) | `feat(api): merged activity feed and shipped list` | spec | 6 G7 |
| T8 (#850) | `feat(web): home screen with verdict, needs you and running now` | T1, T2, T3, T5 | 3 Home |
| T9 (#851) | `feat(web): agent pane with live peek` | T1, T5 | 3 Agent detail |
| T10 (#852) | `feat(web): tickets view with stages and why-stuck detail` | T1, T2 | 3 Tickets |
| T11 (#853) | `feat(web): limits view with so-what sentences` | T1, T4, T6 | 3 Limits |
| T12 (#854) | `feat(web): log view across projects` | T1, T7 | 3 Log |
| T13 (#855) | `feat(web): keys, go-to palette and phone polish` | T8, T9, T10, T11 | 3 Interaction, 4 |
| T14 (#856) | `feat(web): switch to the new UI and delete the old one` | T8 to T13 | 8 |

The focus band (G5) has no ticket here: it waits for the focus
feature's own design, and T10 leaves the band hidden until a `focus`
section exists.
