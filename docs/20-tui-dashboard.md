# 20: a ratatui TUI dashboard as a sub-project

Status: design, approved by the maintainer on 2026-12-02 (option 1: poll by default, Docker build, opt-in gate). No product code ships with this doc; implementation waits for the tickets in section 8.

It designs a Rust ratatui terminal dashboard that lives
in this repository as a sub-project (`tui/`, its own `Cargo.toml`)
and runs alongside the web dashboard (`12-web-dashboard.md`) as
another read-only client of the dashboard API
(`05-dashboard-api.md`).

Decided by the maintainer (not reopened here): a Rust
ratatui TUI, not Python `curses`; the sub-project lives inside
this repository, not a separate repository; the TUI only formats
what a snapshot says and derives nothing; running it next to the
web UI needs nothing extra. Approved 2026-12-02: option 1, poll
by default, Docker build, opt-in gate (section Options).

Conventions: endpoint paths, field names, constants and behaviors
quoted from `serve.py`, `snapshot.py`, `dashboard.py`,
`needsyou.py`, `peek.py`, `limits.py`, the web client
(`src/korapy/web/next/*.js`, `src/korapy/web/api.js`,
`src/korapy/web/next/tokens.css`) and
`docs/assets/dashboard-fixture.json` were read from the tree at
design time. Rust crate versions, terminal behavior and Docker
build facts that could not be verified from the tree are marked
UNVERIFIED with a safe way to learn them. Nothing in this doc
names a person, a host, an account or a private repository; the
generic stand-ins (`host-1`, `repo-a`, `provider-a`) come from the
committed fixture.

Built-for pair, one statement: `serve.API_VERSION` is 1 and
`snapshot.SCHEMA_VERSION` is 18 in the tree (the fixture carries
`schema_version` 18). Ticket T0, the first implementation ticket,
adds one status word per agent row on the server and bumps the
schema to 11; the TUI is built for API 1, schema 18, and every
reference below to the per-agent status word assumes T0 has landed.
Ticket 1402, the ledger Home prerequisite, adds the pipeline
counts section and the parsed decision options, and bumps the schema
again; the TUI reads the new fields and ignores the ones it does not
know yet.

## 1. Scope of version 1 and the Home view

The TUI is a single foreground program attached to a terminal. It
opens on the Home view, reads the local fleet directly (never
through the dashboard API, section 2.1), and quits
from Home with `q`. It is watch-only in version 1: it sends only
GET requests and holds no write path except the `y` copy path
named in section 2.1. Actions
such as pause or cap changes are a later step with their own
design, auth story and approval; version 1 reserves nothing for
them beyond leaving the hint bar free.

Dropped from version 1: `GET /v1/health`, `GET /v1/board` and
`--stream`. Version 1 makes one direct read per poll
(`korapy snapshot --json` on a worker thread, section 2.2); board counts and health
roll-ups are not shown anywhere, and the stream is not opened.
Moved, with the text filter, sort, mouse, OSC 52 copy and the
Tickets, Limits and Log full views, to the "Later" list in
section 1.4.

### 1.1 Home: what it shows, top to bottom

Home is one screen, every pane a boxed table with its title in
the top border, a header row of column names (upper case, bold)
and an underline, each formatting only what the snapshot sent:

- **Title bar with freshness.** The host, then `data as of
  HH:MM:SS, N s ago` from the snapshot's own `now`, ticked by the
  1 Hz ticker between polls so old data reads as old instead of
  passing for current. Freshness counts on a monotonic clock,
  never the wall clock. When the direct read fails, the title
  bar keeps the host and names what failed with the last-good
  age instead (`Snapshot read failed (<detail>); showing data from 40s.`,
  the compact age: `just now`, `40s`, `4m`, `never`), and before
  the first read it names the failure with
  the live retry countdown (`Snapshot read failed (<detail>);
  retrying in N s.`); the agent view
  header names the same sentence once, and the help overlay
  inherits it from the title. The fleet never reads `Cannot
  reach the server`: stopping or crashing the API changes
  nothing on screen, and only a remote-host row could ever read
  unreachable (section 2.4).
- **Verdict line.** `needs_you.verdict.sentence` verbatim
  (`Nothing needs you (N running, N waiting, N held).` when the
  list is empty, through `needsyou.build_section` on the server).
  The TUI never rewords it.
- **Chip line.** The loop chip from the one shared loop wording
  (`words::loop_text`: `Loop frozen` when the holds loop or drive
  record reads frozen, else `Loop paused` when either reads paused,
  else `Loop running, next pass in <pane words>` from
  `plan.next_pass_in_s` (whole minutes, `65 min` for 3900 s),
  `Loop running, next pass due now` when the wait is at or past
  zero), plus the `limits.verdict[]` chips. The status bar reads
  the same wording, so the two never disagree. Chips carry no
  counts the server did not send.
- **Pipeline strip.** One ruled line of the server-sent counts in
  stage order (`queued`, `blocked`, `working`, `in review`,
  `fixing`, `shipping`, `merged`: the seven `tickets.STAGES`
  words) from the one pipeline-counts object the snapshot
  carries (`pipeline.total`, new in #1402), showing `merged`
  where it fits, plus the drive day-cap count
  (`drive.starts_today` over `drive.max_starts_per_day`, reading
  `N of M starts today`) where it fits. The TUI never counts what
  the server did not send: it never tallies ticket stages
  itself, and the counts left the Limits table for this strip.
- **Data-problem lines.** One line per unreadable source behind
  the verdict and limits cards (the per-card data-problem notes
  the snapshot carries), never hidden, never a spinner.
- **Running now.** The `agents` list in snapshot order with the
  server-sent status word per row (new in T0, see the built-for
  pair above; typed in section 2.3) as a ledger table: `STATUS`,
  `REF`, `ROLE`, `AGE` (plus `DOING` at 120 columns, section 5).
  A worker and a reviewer on one ticket are two rows, each with
  its own `role`; at 120 columns a `DOING` column carries the
  server-sent `activity` phrase (never the raw `doing` command
  line, which may hold home paths or credentials; an older
  server sends no `activity`, which reads as the empty dot).
  The server tiers `doing` so the column says where the ticket
  stands: `N local commits unpushed` wins on a live or finished row
  whose worktree holds commits ahead of the remote branch, then the
  fresh heartbeat note, then a sentence from the
  ticket row (stage, round, open pull, check state, live reviewer),
  then a humanized busy command, and `doing_source` names the tier
  the line leads with (`unpushed`, `note`, `ticket`, `command`,
  `unknown`).
  Ended rows fold into one line (`za`
  unfolds them) and the fold count lives in the bottom-border
  label, as do the scroll counts (`N more`).
- **Needs you.** The `needs_you.items` list in the order sent as
  a ledger table: `KIND`, `REF`, `TITLE`, `AGE` (plus `NEXT STEP`
  at 120 columns, section 5). `kind` prints the title word from
  section 2.5, `ref` is `repo#n` (or the check name for doctor
  items), age counts from `since` with an empty age reading `·`.
  A doctor finding arrives here as an item of
  kind `doctor`, with its detail as `why` and its fix text as
  `do`; the TUI does no doctor aggregation of its own. (The
  `attention` section keeps carrying `doctor_failing` and
  `held_attention` rows for the web; the TUI reads neither, but it
  reads the `merge_refusals` rows below.)
  Empty reads `Nothing needs you.` plus the rest of the verdict
  sentence. A Decision row's `do` names the answer step; the
  row's ticket detail and its `options` list (new in #1402) go in
  the detail line, where the Decision detail and answer tickets
  build on them.
- **Merge refusals.** The `attention.merge_refusals` rows (one per
  pull request the merge gate has refused longer than
  `merge.refusal_max_age_s`) list at the foot of Needs you through
  the same ledger table: a spanning `Merge refusals (N)` heading,
  then one row per refusal with `KIND` `Merge refused`, `REF` the
  refused `repo#pr` (the pull request and the ticket in one ref),
  `TITLE` the refusing gate row with its count (`tests+checks (8
  refusals)`), and `AGE` the refused-for age (`2h`, the empty dot
  with no reading). No stale refusal reads no row and no empty
  heading. The row keys are `ref`, `reason`, `age_s` and `count`.
- **REF sizing.** In both tables the `REF` column is sized to the
  longest ref in the snapshot, up to a width cap: the cap is generous at
  100 columns and wider (a full repo name plus a four-digit
  ticket number prints whole) and smaller at 80 columns, where a
  longer ref shortens with the shared marker instead of squeezing
  the title and age out. Refs shorten from the left
  (`…tasks#35`) so the number, the part the operator jumps on,
  always survives; the full ref goes in the detail line. A cut is
  always marked (`…`, `~` in ASCII), never silent. Tight tables
  shrink `TITLE` (or `DOING`) first, never `REF` or `AGE`, so the
  ticket number survives.
- **Limits, third under both.** The Limits table is its own
  full-width pane under Running now and Needs you at every width:
  `NAME` and `READING` (plus `NOTE` at 120 columns, section 5).
  A meter prints its
  number and its allowance tick (`████░░░░╎░ 42% weekly`); a
  sentence row (a card with no meter) spans `READING` (and `NOTE`
  at 120 columns). When Limits holds focus its `so_what`
  sentences move to the detail line; an unreadable source reads
  as its data-problem note, never an error and never a guessed
  number. The `so_what` sentences stay server-derived, computed by
  `korapy.limits` from the snapshot's own sections.
- **The fixed detail line.** The focused pane keeps one detail
  line at its foot: the selected row's `why` and `do` (for a
  Decision, the ticket detail and the options), so rows never
  jump on `j` and `k`. Nothing else on Home moves with the
  selection.
- **Focus and selection.** Body rows drop column rules and align
  on whitespace so the screen stays calm; the one focus rule is
  the heavy underline (`┝━━┷━━┥`, `+====+` in ASCII) under the
  focused pane's header, thin everywhere else. Selection is a
  full-width reverse bar (reverse video is an attribute, so it
  survives `NO_COLOR`), underlined where no colour reaches,
  never a `>` marker. One rule everywhere: Home rows, Agents
  rows and Decision options share it. Colour uses the
  terminal's own tokens only (section 4): focus border and title
  accent, unfocused borders dim, `◆` you, `✕` err, `▲` warn, `‖`
  and `○` idle, `●` and `✓` ok. Meaning never lives only in
  colour: every state is a glyph plus its word, the selection is
  reverse video, the focus is the heavy underline, the meters
  print their number and tick, an old reading prints `old data`.
- **Peek.** `GET /v1/peek?repo=&number=&role=` for the selected
  row's ticket and role (section 2.1), plain text as returned,
  scrolled with the movement keys while the pane holds focus. At
  120 columns Peek draws below the three tables (section 5); at
  80x24 it is not drawn and draws no poll, while focus and
  selection keep working on the tables. A paused pane holds its
  entry at every height: when the lists squeeze it to one row it
  shows the held row with its above/below counts, never the
  newest entry, even with no body budget left (the held row takes
  the underline's place and the pane draws no underline); only a
  following pane pins the newest head in the one-row form
  (ticket 1969).
- **Hint bar.** The version 1 keys (section 3), generated from
  the same key table as the help overlay, so the two can never
  disagree. On Needs you and Running now the `Enter` pair names
  what `Enter` does on the selected row (`details`, `open` or
  `limits`), and stays out where `Enter` does nothing. On Needs
  you the bar also names `y yank`, which copies the shown
  ticket URL.
- **Status bar.** Every screen keeps a two-line, borderless bar at
  full width: line one is the key bar above (or the prompt while a
  search, filter or answer prompt reads, which replaces it), line
  two is the status line of prioritised segments fitted by dropping
  the lowest priority first. Segments in keep order: feed state
  (ok with the as-of age, or the failure sentence with the
  last-good time; before the first snapshot
  `waiting for the first snapshot... Ns` with the counting seconds),
  loop (the shared `words::loop_text` wording the title chip reads:
  `Loop frozen`, `Loop paused`, or the running countdown), quota
  with the GitHub budget, disk only when not
  healthy (the fullest path at or past 90% full), default branch
  (the last pass's per-repo readings from the drive section's
  `branch_readings` map, in the pass summary's own words; red and
  unreadable in the error tone, sharing the disk tier's keep with
  disk first, so no existing priority changes), search/filter
  while active (always kept), transient notice while its toast
  lives (errors in the error tone), mouse hint (`mouse off`,
  dropped first). A poll error prefixes the key bar with its short
  reason. No segment guesses: a missing field omits its segment.
  The accepted cost of the unified loop wording: on an 80-column
  down screen the running countdown no longer fits beside the
  pinned outage text, so the loop segment drops and the outage
  text stays (the title chip still names the loop).
  The hint bar generation from the key table is unchanged.

What the ledger costs, stated plainly: at 80x24 the rules cost
about six rows, so the live 17-item list shows about 7 rows where
today's screen shows 10; the `why` of unselected rows is not
visible at a glance, only the selected row's in the detail line;
and Peek still has no room at 80x24.

Deleted from the old design: the attention band, the board
counts, the doctor-rows panel, and the unboxed lists. There is no
attention band: the verdict line plus Needs you carry what needs
the maintainer. There are no board counts: version 1 shows no board
rows. There is no doctor-rows panel: doctor findings are
needs-you items. The old unboxed lists are gone: every pane is a
ruled table, and the pipeline counts and the decision options
come from the server (new in #1402), never counted or parsed on
the client.

### 1.2 The full-screen agent view

`Enter` on an agent row opens the modal Enter popup over a dimmed
Home for that agent id: the row's facts (status word, ticket,
stage, run time), the doing line from the screen-safe `activity`
phrase (never the raw `doing` command line), the pipeline counts
for its ticket, and its peek text from one `/v1/peek` call when
the popup opens. `Enter` on
a needs-you item opens one popup with both merged when an agent
row reads (a Decision with a live row reads its question and
options beside the agent facts); an item with no agent row (a
decision with no live row, a stuck or failed-checks ticket with no
live row, a doctor finding) opens the
popup instead: the full title, the ticket URL the server sent
(only an `http(s)` one, never a built forge URL) above the
dashboard URL for the route the snapshot sent (under the polled
server address), the why and do lines in full, the label that put
a decision here, its age, and the one command that answers it
(`gh issue view <number> -R <repo>`, which pastes). The popup
carries the `Summary`, `Log` and `Peek` tabs (`Tab` switches, `L`
jumps straight to `Log`); `Enter` on a Needs you or Running now
row, an Agents screen row or a search result opens it (drawn over
the Agents table too), `L` on any
of those opens it on `Log`; `Enter` inside an agent popup, or
inside a Decision popup that merged an agent row, opens the
full-screen agent view, which complements the popup. The box hugs
the visible tab (each tab sizes from its own content, so a short
tab never pads a blank gap); a pure agent popup whose row leaves
the snapshot reads `this agent is no longer listed` and toasts it
once, staying open like the Needs-you gone path; a Peek tab with
no session text reads the one unavailable line instead of a
doubled header; and a finished agent's peek title reads `ended`,
never the follow word (the full agent view reads the same). The
`Log` tab shows the ticket's progress as twelve steps (`Filed`,
`Ready`, `Taken by a worker`, `Worker running`, `Pull request`,
`Code review`, `Fix rounds`, `UI review`, `Checks green`,
`Approved`, `Merged`, `Closed`) with `STATE`, `STEP`, `WHEN`,
`FOR` and `DETAIL` columns, a now line above them
(`Now: <step>, <reason>` while a step runs,
`Now <state>: <step>, <reason>` otherwise), and the header
(title, project, round, pull number, filed age, the
`data as of` age). Every state pairs its glyph with its word
(`✓` done, `●` now, `▲` waiting with the reason, `✕` failed,
`–` skipped, `·` n/a, `?` unknown, `○` next; `--ascii` maps
them to `v`, `>`, `^`, `x`, `-`, `.`, `?`, `o`); an approximate
time carries `~`. Step 1 derives the ladder only from the
snapshot (the ticket row plus the agent rows): every gap reads
`?`, the UI review step stays hidden, and `Filed` always reads
`?` with `filed ? ago` in the header, because `since` names the
current stage's entry, never the filed time. Past the queue no
earlier step reads next or waiting (a missing worker row still
reads done once the stage proves the run, except on `working`,
where no joined row reads `?` unknown with `worker not seen`),
the checks rollup is
never guessed from the activity text, and exactly one step is
current: the wait reason stays on the `▲` step that stalls while
later steps read plain `○` next. When `GET /v1/timeline`
answers, the tab maps its steps instead (normalised so the
story stays honest: once `Merged` or `Closed` reads done, an
earlier `now`, `waiting` or `next` row reads `?` and the now
line names the last done step; past the current step a live or
waiting row reads plain `○` next; only the current row reads
bold), with the `Recent events (repeats folded)` list below.
The snapshot's agent rows fill the timeline's `unknown` worker
and review steps (the server looks its agents up under another
repo spelling, so without this a running worker reads `?`).
A row joins its ticket by number plus the full repo spelling on
both sides or the project both sides name (agent rows file
under a short or aliased spelling on live data; the bare repo
name alone never joins), and an agent popup resolves the
ticket's full spelling for the fetch, so its header names the
real project and round. The header's pull falls back to the
timeline's number when the snapshot row carries none. A failed fetch falls back to
step 1 with an `older data` note. The timeline
fetch waits up to 15 s (past the 5 s snapshot budget) with a
`loading timeline…` mark over the snapshot ladder meanwhile.
The tab refetches at most every 10 s while open; a failed direct read keeps
the last good ladder with the same failure sentence the Home
title bar names, with frozen durations. `j` `k`
`g` `G` (`G` clamps to the drawn bottom, so `k` moves up from
it) `Ctrl-d` `Ctrl-u` scroll, `y` copies the URL and `Y` the
reference, `Esc` goes back one level and `q` closes. A limit
item, which names no ticket of its own, parks focus on the
Limits pane that shows its sentence instead. `Esc` steps back
(confirm, help, closed) and never quits; `q` closes the popup,
backs out one level elsewhere, and quits on Home; `Ctrl-C`
always quits at once. The Tickets, Limits and Log full views stay
later work (section 1.4): version 1 has Home, the Enter popup,
the agent view, peek focus, search, the `:` line, help, the
Agents screen, and nothing else. `korapy-tui --plain log <ref>`
prints the same ladder without a box and without cutting text
(a header line, the now line and the table); for a ticket
outside the snapshot the timeline still prints when it
answers (with `?` for project and round, and the timeline's
pull when it names one), exiting 0; only a ticket with
neither source reads `no log yet`. The now step reads bold
only on a colour terminal, and a pipe carries no escapes in
any mode. `NO_COLOR` keeps every glyph and word.

#### The full-screen agent view (ticket 2238)

`Enter` inside an agent popup opens the full-screen agent view
for that agent id (`draw_agent` in `tui/src/render.rs`; the
header from `agent_header` in `tui/src/peek.rs`; the body from
`layout_rows`, with `rule_row` and `is_rule_row` in
`tui/src/peek.rs`; the hints from `hint_pairs_agent` (with
`hint_keys_agent` below 80 columns) in `tui/src/keys.rs`). The
view answers what one agent is doing
right now and what its session said, on one page with a title,
labelled facts and no per-line rules.

- **Header, 4 rows.** Row 1 is the bold title
  `Agent <ref> <role>` (the id when the row names no ticket),
  with the status glyph and its word on the right
  (`● running`). Row 2 carries dim labels with text values:
  `model <model>`, `stage <Stage, round N>` (omitted when the
  ticket names no stage), `doing <activity>` (the screen-safe
  `activity` phrase, never the raw `doing` command line; the
  empty dot with no reading). The activity appears once: row 2
  owns it, and the log sub-title below never repeats it. Row 2
  wraps to two rows under 100 columns (model and stage on the
  first, doing on the second). Row 3 is a heavy rule across the
  frame. Row 4 is the sub-title `Session log` with the existing
  follow words in parentheses: `Session log (following)`,
  `Session log (scrolled, N above)`, `Session log (paused, G to
  follow)`, `Session log (ended)` for a finished agent.
- **Log, no per-entry rules.** One shared core draws every peek
  surface (`layout_rows` in `tui/src/peek.rs`, read through
  `body_rows`; `entry_layout` is its lockstep anchor map, and
  `rule_row` builds the one rule both lay). No rule separates
  two entries of the same group on any surface. Each entry
  reads one row per event: dim `HH:MM:SS`, the existing kind
  column (`says`, `prompt`, a tool name, `error`, `unknown`),
  text in the default tone, and wrapped continuations indented
  under the text column. One dim rule appears only on a group
  change, when the kind changes from a tool result back to
  `says` (between turns). The rule policy is one for the core,
  so it reads the same on the Home peek pane, the Agents-table
  peek, the popup Peek tab, the agent view, and `--plain peek`.
  The implementation changes `layout_rows` and `entry_layout`
  together, so the drawn rows and the held-row anchors can
  never disagree. No column head row: the timestamps name the
  columns, so `TIME KIND TEXT` stays out.
- **Footer.** At 80 columns and up:
  `q back  Esc home  j/k scroll  G follow  r refetch  ? help`
  below 80 columns the keys alone: `q Esc j/k G r ?`. `q` backs
  out to the screen `Enter` opened the agent view from (Home or
  Agents, restoring the peek openness it found); `Esc` always
  lands Home. The two never read as duplicates because they
  land in different places. Every key comes from the one key
  table in section 3, so the bar and `?` can never disagree.
  The scroll and follow keys show because the view scrolls
  (`j`/`k`/`g`/`G`/`Ctrl-d`/`Ctrl-u`) and follows (`G`).
- **States.** Loading reads `Session log: loading` (no
  spinner). No session reads `Session log: no session to
  peek`. An unknown agent keeps its existing sentence (`this
  agent is no longer listed`). A finished agent reads
  `Session log (ended)` with `(session ended)` as the last
  row.
- **ASCII and `NO_COLOR`.** `-` for the thin group-change
  rule, `=` for the heavy header rule, `*` for the running
  glyph, `~` for truncation; every glyph keeps its word, and
  `NO_COLOR` keeps every glyph and word with no colour.
- **Saved and down.** A saved copy inserts its title row first
  (`saved copy, <age>`, the section 2.6 wording) above
  the header rows; while down, the section 2.4 outage sentence
  reads once below the header rows. Neither adds a screen word.
- **Constraints respected.** The screen-word ban list in
  section 2.5 holds (so no `Live log`), foreground-only
  colour, display-width arithmetic, no animation.

80-column sketch (row 2 wrapped, group-change rule between the
tool result and the next `says` turn; every row is exactly 80
cells, padded with trailing blanks; row 1 right-aligns the
status pair; row 1 is bold, the row-2 labels, the timestamps,
and both rules read dim):

```
Agent repo-b#7 worker                                                  ● running
model m1   stage Working, round 1                                               
doing running the board sync                                                    
================================================================================
Session log (following)                                                         
19:40:00 says     curve summary written                                         
19:40:01 tool     board sync done, 12 files                                     
--------------------------------------------------------------------------------
19:40:02 says     review pass started                                           
q back  Esc home  j/k scroll  G follow  r refetch  ? help                       
```

120-column sketch (row 2 on one line, same entries wider; every
row is exactly 120 cells, padded the same way):

```
Agent repo-b#7 worker                                                                                          ● running
model m1   stage Working, round 1   doing running the board sync                                                        
========================================================================================================================
Session log (following)                                                                                                 
19:40:00 says     curve summary written                                                                                 
19:40:01 tool     board sync done, 12 files                                                                             
------------------------------------------------------------------------------------------------------------------------
19:40:02 says     review pass started                                                                                   
q back  Esc home  j/k scroll  G follow  r refetch  ? help                                                               
```

Approved screen words (ticket 2238): `Agent`, `model`,
`stage`, `doing`, `Session log`, `following`,
`scrolled, N above`, `paused, G to follow`, `ended`,
`Session log: loading`, `Session log: no session to peek`,
`this agent is no longer listed`, `(session ended)`. No other
new word ships with this change.

Decisions (ticket 2238, recommended option approved):

1. Group separator: between turns only, on the shared core
   (one dim rule when the kind changes from a tool result back
   to `says`, on every peek surface).
2. Section title: `Session log`.
3. Footer keys: `q back` and `Esc home` (`q` returns to the
   opener, `Esc` always lands Home).
4. Column head row `TIME KIND TEXT`: omitted; the timestamps
   name the columns.

Frame tests the implementation ticket must carry (tests-first
contract for that ticket): no rule between same-kind entries on
the agent view, the Home peek pane, the popup Peek tab, and
`--plain peek`; exactly one dim rule on a turn back to `says`
on the same surfaces; `layout_rows` and `entry_layout` agree
row-for-row (the held-row anchors move with the drawn rows);
header labels (`model`, `stage`, `doing`) with one `doing`
line; the full footer bar at 80 and 120 columns, the key-only
bar below 80 columns, and the `q`/`Esc` destinations (opener,
Home); no non-ASCII byte in the ASCII frame; no banned section
2.5 word on screen; every row within the frame width at 60, 80
and 120 columns; the five state sentences (loading, no
session, unknown agent, ended, following), plus the saved-copy
first row and the single down sentence below the header; a
`NO_COLOR` frame that keeps every glyph and word.

### 1.3 The Agents screen: one table of every agent

`a` opens the Agents screen from Home (`:agents` does the same,
as does a bare `korapy-tui agents` at startup);
`Esc` and `q` go back Home, never quitting. It is one ruled table
of every agent, answering what every agent is doing right now and
since when:

- **Header.** The title words Home uses (same host, freshness and
  outage wording, including the direct-read failure
  titles), then one counts line from the server: the slots part,
  the role parts, then the project parts (`3 of 6 slots`,
  `2 workers, 1 reviewer`, `proj-a 1, proj-b 1`, joined on screen
  with ` | `). In this line the TUI counts nothing itself except
  the running-long fallback below, for a server without that
  tally (the table title and the group dividers do count the rows
  they list): roles read `agents_summary.by_role`, projects
  read `capacity.by_project` (the only server-sent per-project
  tally; `agents_summary` carries roles, statuses and the
  running-long tally, never
  projects), the leading total sums the role counts, and the slots
  read `capacity.total_cap`. A part the snapshot does not carry
  is left out: no cap reads `3 agents | ...`, and no summary
  reads the slots only (`2 of 10 slots` from `capacity.live`).
  The summary covers only rows whose state is not finished, so
  its total can sit below the rows the table lists (failed rows
  show, ended rows fold but count); the header reports the
  server's accounting either way. The `long` tally counts running
  and quiet rows only, so a live row the server marks
  running-long appends `▲ 2 running long` (`^` under `--ascii`);
  an ended, failed or lost row never joins it. A snapshot from a
  server without the tally falls back to counting live rows the
  server marks running-long.
  Failed and lost agents are rows too;
  ended agents fold under `za` exactly like on Home.
- **Columns.** `TICKET` (8, the short ref, cut from the left so the
  number survives), `PROJECT` (10, cut at the end), `ROLE` (8),
  `STARTED BY` (11), `RUNNING` (7, right-aligned, `▲ ` plus at
  most five characters for a live row the server marks long,
  `^ ` under `--ascii`), `MODEL` (12,
  the provider prefix stripped), `DOING` (flex, min 14, the last
  activity note, `·` when empty, `-` under `--ascii`), `TITLE`
  (flex, min 20). As the screen narrows the columns drop in this
  order: `MODEL` under 132, `DOING` under 100, `STARTED BY` under
  86, `PROJECT` under 72, keeping `TICKET`, `ROLE`, `RUNNING`
  and `TITLE` down to 60 columns; under 60 each row becomes two
  lines (ticket, role and running on the first, title on the
  second). `RUNNING` reads `45s`, `41m`, `2h05`, `3d04`, then
  `99d+`. A column the snapshot does not carry is hidden, not
  filled with `?`: `STARTED BY` drops when every id is unknown,
  `DOING` drops when every activity note is empty.
- **Rows.** One divider group per status word with its count
  (`● running (2)`, `◐ quiet (1)`, `✕ lost (1)`, `✕ failed (1)`),
  then the ended rows unless folded (`○ 41 ended, za to unfold`
  in the bottom border); the sort applies within each group and
  `s` cycles it through running, ticket, project and role while
  `S` reverses whichever one shows (ties keep snapshot order
  either way; the sort label sits in the bottom border, e.g.
  `sort: RUNNING`). Lost and failed rows carry the glyph and
  word Home uses. Only the group glyph, the dead-row prefix and
  the running-long mark carry a status tone (ok for a running
  group, err for lost and failed, warn for the mark, dim for
  ended rows); every other cell reads the text tier, and the
  selection bar reverses a neutral row with the glyph keeping
  its hue, as on Home. Every field comes from the snapshot's
  agent items; running time counts the snapshot's own `now`
  minus `started_at`, never the machine clock; no value is
  invented.
- **Detail line.** The fixed foot of the table follows the
  selection: a live row names its doing, model and id
  (`doing <activity>   model <model>   id <id>`), led by
  `why running long: <project> <roles> typically take <dur>`
  for a live row the server marks long (the typical time only
  when the server sends it); a lost, failed
  or ended row names its status word and when it was last seen
  (`✕ failed, last seen 3d04`, `?` with no reading). The
  running-long clause reads only for a live row the server marks
  long, so it stays out on older schemas and off ended, failed
  and lost rows.
- **Peek.** Below the table on wide, tall screens (120x40 and
  up) `p` opens the peek and pins follow to the selection,
  exactly like Home; under that the table owns every row. The
  worker fetches only while the pane is open, so a closed pane
  costs zero calls.
- **Empty.** Zero agents reads `No agents running.` plus the
  `Next starts` list from the plan (the counts line reads
  `0 of 10 slots`, slots only without a summary).
- **STARTED BY.** The starter word prefers the snapshot's
  `started_by` word when it sends one (schema 13), else one prefix
  table over the agent id: the longest matching prefix wins, and an
  id no prefix opens (with no server word) reads `?`:

  | Prefix | Starter |
  | --- | --- |
  | `korapy-coord-`, `coord-` | coordinator |
  | `korapy-hand-`, `hand-` | hand |
  | `korapy-agent-`, `agent-` | loop |

  The maintainer edits this table and its copy in
  `tui/src/agents_view.rs` when a new launcher arrives.
- **`DOING`.** The server's `activity` phrase only, never the
  raw `doing` word (a path or credential could ride there): with
  no `activity` the row reads empty (`·`, `-` under `--ascii`),
  and with no `activity` anywhere the whole column drops instead
  of printing a marker under every row. `tui/src/model.rs` keeps
  the one optional field; every other reader goes through it.
- **Keys.** The selection is the full-width reverse bar; `Enter`
  opens the existing per-agent view for that row (`Esc` there
  returns to Agents); `p` opens the peek below the table and pins
  follow to the selection; `/` searches ticket, title, role,
  project and started-by (highlight and jump, never hiding rows,
  `n` and `N`); `y` yanks the row's ticket URL (the dashboard
  address for the row's ticket under the polled address) and `Y`
  yanks its reference (`repo#n`), one meaning per key on both
  screens; a ticketless row flashes instead of copying; `s`
  cycles the sort and `S` reverses it; `za`
  folds the ended rows; `r` refetches; `?` help is generated from
  the key table. One focus only: `Tab` and the `g` jumps stay
  quiet on this screen. The Home hint bar names `a` at every
  width (`a agents` at 100 columns and up, the bare key below
  that) and `?` help names it too.
- **`--plain agents`.** `korapy-tui --plain agents` prints the
  same table once with no box: lowercase heads
  (`ticket project role started by running model doing title`),
  every column but the last padded to its widest cell by display
  width (so CJK titles keep the grid), titles never cut, one
  blank-free line per agent and no trailing blanks, so it pastes
  into a chat or a terminal without the
  full-screen UI. With no agents the print names `No agents
  running.` plus the `Next starts` lines instead of bare heads.
  The print keeps the screen's groups (one
  divider per status word) and its counts line; `▲` becomes `^`
  under `--ascii`. Glyphs mirror to ASCII as on screen
  (section 4).

### 1.4 Later, each with its own ticket when a user asks

None of this is in version 1, and version 1 code must not
half-build it: a text filter over the agent list, sort by a
chosen column, mouse support (click to select, wheel over peek),
copying the peek lines through the terminal escape, the Tickets
full view, the Limits full view, and the Log full view. (Copying
the ticket URL, `y`, is in version 1: inside tmux it pipes the
URL into `tmux load-buffer -w -`, else it writes the OSC 52
sequence with no capability probe, and a toast bottom-right names
the outcome (success 2 s, error 4 s, replacing the old) where the
terminal refuses the sequence.) Sort and filter are display operations
over rows already received; when they land they must be labelled
as a local view and must restore snapshot order on reset, so the
default view never disagrees with the snapshot about urgency.

Features of the reference TUI that come later, not in version 1:
fullscreen render pushed by the SSE stream as the primary mode
(version 1 polls; section 2 keeps no stream at all), a command
palette, multiple saved views or layouts, and any action keys.
Each arrives only with its own design note or ticket; the
version 1 layout leaves no placeholder UI for them.

## 2. Data contract

### 2.1 Endpoints the TUI calls

The TUI reads the local fleet directly, never through
`korapy serve`: every poll runs `korapy snapshot --json` as a
subprocess on a worker thread (the one `snapshot_run` seam,
section 2.2), and stopping or crashing the API changes nothing
on screen. It is a client of `korapy serve` on loopback only
for what the snapshot cannot carry (default
`http://127.0.0.1:8420`, `serve.port` in `serve.py`). It calls
exactly these routes, all GET, all read-only:

| Route | When | What the TUI does with it |
| --- | --- | --- |
| `korapy snapshot --json` (subprocess, never HTTP) | every poll (default 5 s, section 2.2) | the one document Home formats |
| `GET /v1/version` | once at startup, once after any schema warning | reads `{api, schema_version}` (built for API 1, schema 18 after T0) and compares with the pair it was built for |
| `GET /v1/peek?repo=&number=&role=` | on peek focus, selection change, or explicit refresh while peeked | plain text into the peek pane; no `last` reads the newest entries (`peek.MAX_ENTRIES`, 40), an explicit `last` reads lines at most the server cap (`peek.MAX_LINES`, 50; larger values clamp, section 1 of the API design) |
| `GET /v1/timeline?repo=&number=` | when the Enter popup opens on a ticket, and while it stays open (at most every 10 s; each fetch waits up to 15 s) | the ticket's steps and folded events into the Log tab; a 404 or a failed fetch keeps the snapshot ladder with the `older data` note |

The one exception to read-only is the copy key. `y` runs
`tmux` (only inside tmux, only on `y`): first `tmux load-buffer
-w -`, piping the shown URL on stdin, then (only after a
`load-buffer` success) `tmux show-options -gv set-clipboard` to
ask whether the server forwards it. Both run through the one
injected clipboard seam (`tui/src/clipboard.rs`): argv only,
never a shell string, with the child's stdin closed and its exit
read on a bounded wait (1.5 s, killed on expiry), and the copy
itself runs on a worker thread posting `CopyDone` back through
the one channel, so a missing, old or wedged tmux fails the
route instead of blocking keys, redraws or the toast. Each copy
carries a sequence id, and an answer for an older `y` drops
before the fold, so a slow copy never overwrites a fresh toast.
When the
tmux route fails the TUI still sends terminal OSC 52 writes
(plain, then the DCS-wrapped passthrough, which needs
`allow-passthrough` on); outside tmux only the plain OSC 52
write runs, and a write is only ever a send, never a verified
copy. Tmux owns the clipboard write on the first route, which
works with the stock `allow-passthrough off` plus
`set-clipboard` set on tmux 3.2 or newer (the `-w` flag needs
3.2); a server reporting `set-clipboard off` still reads as
unverified (the toast says `copy sent, terminal did not answer`).

The second exception to read-only is the answer flow. A Decision
popup answers from the dashboard: its rows list the sent options
(one marked recommended; the text shortens before the mark at
narrow widths, never the reverse), `d` for discuss and `o` for a
free-text answer; under the rows a pinned who-acts line names who
the send reaches, visible at every size. The confirm line (or the
risky confirm screen, which prints why and never sends `--confirm`
on its own) sends through `korapy answer <ref> <N>
[--message=TEXT] [--discuss]` run as a subprocess with argv only,
never a shell string (the message rides one `--message=TEXT`
argument, so a leading-dash word never parses as a flag). `m` on
the confirm line opens a note box, sent as the pick plus the note
and echoed as its first line on the confirm line, like a typed
answer echoes its own. Pastes insert literally: the terminal
wraps them (bracketed paste, restored on every exit path including
signals), so a multi-line paste lands in the box instead of firing
keys; without bracketed paste an armed confirm still stays safe,
because only `Enter`, `Esc` and `m` act there (`Ctrl-C` still quits),
and the bottom keys name what acts in each mode (no `q close` with
a box open, no `Enter send` while a post is in flight). The TUI holds
no token and calls no forge.
Both runs go through the one injected answer seam
(`tui/src/answer_run.rs`, `run_answer` and `run_nudge` with the
`korapy` literal): stdout and stderr drain on threads while the
exit polls on a bounded wait (60 s, killed on expiry, missing
`korapy` reporting `NotFound` so the exact command shows to yank
instead), each run on a worker thread posting `AnswerDone` /
`NudgeDone` back through the one channel, like the copy path. An
`Enter` inside 250 ms of the pick is the same reflex, not a send
(the loop drops it before the fold, on the option and typed
confirms alike). Right after a posted answer
that named a live agent row, `korapy resume <repo> <N>
--message` nudges the waiting session with a one-line note (asked,
not answered, after a question); the
answer stands however the nudge lands (`posted, the agent will
pick it up on the next pass`). Kept text lives in per-box draft
files under the TUI state directory (`tui-drafts/<ref>.answer.md`
and `<ref>.discuss.md`, mode 0600, owner-only dir, atomic
write), never the answer's only copy: a failed post, a closed
terminal or an `Esc` keeps it, the next open of the same box
restores it with a `draft restored` line (an unkeyed file from
before the split restores as an answer draft), and the post
deletes it. A decision whose repo has no configured project still
posts the marker comment through the forge seam when one reads,
else refuses in words (`cannot answer from here: open the ticket
(exit N: <reason>)`, carrying the failed send's exit code and first
error line after the ticket action, `y` on the rows copying the
URL). A live
read older than the answer bound refuses with its age as a noun
(`not answering: data is 28 d old, refetch first`), never with
`ago`. A test pins this allowlist: the three
spawn forms (`tmux` for copy, `korapy answer` / `korapy resume`
for the answer flow, `korapy snapshot --json` for the fleet)
with their exact argv shapes, and no
other spawn, exist in `tui/src`.

The filtered views (`/v1/agents`, `/v1/quota`, `/v1/capacity`,
`/v1/disks`, `/v1/projects`, `/v1/events`, `/v1/journal`),
`/v1/tail`, `/v1/board`, `/v1/health` and `/v1/stream` are not
called in version 1. `/v1/tail` is not called in version 1: the
peek pane reads `/v1/peek`, which renders agent output, not
activity lines. The snapshot already carries every section Home
shows, and one document per poll keeps every pane timed against
the same `now`. That is one fact, one fetch. If a later version
shows a per-project log it will add `/v1/journal` then, with its
own ticket.

The peek document is `{peek: {state, lines, truncated}}`
(`peek_for_ticket` through the one bounded reader in `peek.py`):
the newest 40 entries from the end of the live session file of
the ticket and role (the most recently written activity, whichever
directory holds it), each line `{at, kind, text, head}` with the
entry's local-offset stamp (`--:--:--` when the entry carries no
time), its kind (`says`, `prompt` for the run header, a tool name
for a tool call or result, `error` for a failing result, or
`unknown` for a diagnosed-unparseable record; older servers send
`result` for a result), the one-line text, and whether the row
opens its session record.
The read starts at 32 KiB and quadruples toward 40 rendered
entries, never past 1 MiB. Streamed text fragments join into one
`says` line per message, and a run's terminal echo drops whenever
its run streamed any delta, so a finished turn shows its message
once even with tool results in between; a tool result keeps its
head row (the one-line command, description, or first output line)
and a count of the cut output, and the newest multi-row entry keeps
a bounded body behind the head so the pane can fold them on the
contract instead of re-inferring the boundary from the text shape.
An explicit `last` asks for the newest lines instead, clamped to
50. A
missing or unreadable session answers 200 with
`state: not-available` (the pane states the miss, never an empty
pane); a peek never answers 404 for a missing session, and the
TUI never retries in a loop (one fetch per selection change or
explicit refresh). The TUI strips control and escape characters
from peek text, stamps and kinds before rendering, so a control
byte in agent output can never move the cursor or the terminal
state. The pane lays one entry per event row (`HH:MM:SS`, kind,
text with wrapped continuations indented), one dim rule only on
a group change and no per-entry rules anywhere, both laid by
the one shared core (`layout_rows`, with `entry_layout` as its
lockstep anchor map, so the drawn rows and the held-row anchors
stay one change), folded results (`+N lines`), and the
`Session log` sub-title in the agent view.

Auth: version 1 talks only to a loopback server. On a loopback
bind the server requires no token: every request must carry a
loopback `Host` (`127.0.0.1`, `localhost` or `::1`, with any
port), and anything else answers 421 before routing or auth
(`05-dashboard-api.md` section 3). The TUI sends `Host`, reads
no token file, and sends no `Authorization` header; there is no
token path in the Rust code at all. A `401` answer reads as
`Wrong token: this server answered 401.` in the footer, reusing
the web's words. A non-loopback `--addr` is refused at startup
(exit 4): remote use is a later design with its own auth story.

### 2.2 Polling is the contract

Polling is the base contract, exactly as `05-dashboard-api.md`
section 2 decides for every dashboard: the TUI runs one direct
read (`korapy snapshot --json`) per poll on a fixed interval
(default 5 s, like the web client's `POLL_MS` in
`src/korapy/web/api.js`) on a worker thread, so a slow build
never blocks keys or redraws. The interval is a named constant
in the TUI with a `--poll-s` flag override; it is not a korapy
setting, because no other reader shares it and a second
resolver for the same fact would be a bug. Every read builds
fresh (measured about 0.8 s wall on the host the ticket timed):
there are no conditional requests, no ETag slot, and no 304
path; a poll that outlasts its interval simply lands late, and
the TUI treats late data as the normal case, not a failure to
cache.

The one direct seam is `run_direct_fetch_from` in
`tui/src/snapshot_run.rs`, and it is the only `Command` site in
the crate: argv only, never a shell string, stdin closed, the
exit read on a bounded 60 s wait (killed on expiry), stdout
capped at 512 KiB, and `failure_reason` (missing `korapy` on
PATH, the exit code, the 60 s timeout, the 512 KiB cap, the
first non-JSON line) is the one refusal text every failure
sentence renders.

Slow versus failed: the connect and read timeouts are flags
with documented defaults (`--connect-timeout-s`, 3 s, and
`--read-timeout-s`, 5 s) and apply to the loopback HTTP calls
(version, peek, timeline) only. A failed direct read never
reads as "cannot reach" and never names a server: it reads as
`Snapshot read failed (<detail>); showing data from 40s.` with
the last-good age (section 2.4), because the API is not in the
fleet path and `korapy serve` being restarted is not even an
event. The header shows the TUI's own read time when a
read took over 2 s.

There is no stream in version 1. A consumer that never opens the
stream is fully correct, which is the same rule the API design
sets for every dashboard.

HTTP transport: a small HTTP/1.1 client over the Rust standard
library `TcpStream` for loopback, plus `serde` and `serde_json`
for the documents (section 6). No async runtime and no HTTP
crate in version 1: the requests are two fixed GET shapes, the
replies are JSON or the peek document, and there is no stream to
hold open. UNVERIFIED: whether `ratatui` and its terminal
backend fit that dependency set at current versions; learn it in
the first build ticket by pinning the crates and building in
Docker (section 7), and record the resolved versions there.

### 2.3 Where the snapshot types live

All snapshot types live in one Rust module, `tui/src/model.rs`:
one struct per document section (`Snapshot`, `FleetHeader`,
`AgentRow`, `Quota`, `Capacity`, `Resources`, `Disk`, `Drive`,
`Attention`, `Plan`, `Holds`, `Limits`, `NeedsYou`,
`BoardCounts` is absent in version 1, `Version`, `Health` is
absent in version 1), deserialized with `serde`. That module is
the single place the wire shape is named, the Rust mirror of the
one fact, one place rule: every pane takes the typed model,
never raw JSON, and no other module names a snapshot field.
The wire shape is not one happy-path struct per section: the
API's degraded shapes are part of the contract, so `model.rs`
names them explicitly. Every section in `snapshot.ERROR_SECTIONS`
(`agents`, `quota`, `capacity`, `resources`, `disk`, `drive`,
`tickets`, `projects`, `needs_you`, the exact set the health
roll-up checks) may arrive as exactly `{"error": ...}` and must
deserialize as that variant, never as a parse failure. The panel
sections (`snapshot.PANEL_SECTIONS`: `attention`, `plan`,
`github`, `holds`, `limits`) never error: they read their own
state instead, so `attention` with `state` unknown sends the
string `unknown` for its lists, and `plan` does the same when
its state is unknown. `AgentRow.idle_s` is an untagged
integer-or-`unknown` type (`dashboard.agent_state` sends both).
A model that only parses the ready shapes fails on exactly the
degraded snapshots section 2.4 promises to render, so ticket T1
pins these variants with mutated fixtures (section 8).

The never-derive rule, enforced there:

- Every field the server sends arrives ready made and is only
  formatted: the per-agent status word `status` (new in T0,
  section 1.1; the only agent state word the TUI prints), `derived`,
  `idle_s`, `doing`, `doing_source` (schema 15), `activity` (schema 13), the running-long
  verdict `long` with its `typical_s` (schema 13),
  `command` and `command_age_s` per agent,
  `state` (which may read `stale`, read but never printed: `stale`
  and `stalled` stay under the section 2.5 ban),
  `fleet_header.stale_s` when the snapshot stamps it (the
  registry's quiet bound in seconds; absent when the collector
  passes None, as in the fixture header), the `needs_you`
  verdict and items, the `plan` waits and countdown, the `holds`
  loop record, the pipeline-counts object and each Decision
  item's `options` list (both new in #1402), board `drift` is not
  shown in version 1. The TUI contains no urgency table, no
  status classifier, no idle computation, no stage tally, no
  ticket-options parser, and no staleness math beyond showing an
  age the snapshot's own `now` anchors (an age is `now` minus a
  sent timestamp, formatted on the monotonic clock; the verdict
  words always come from the document). It never ports the web's
  `agentStatus` classifier: T0 moves that decision to the server
  once, and both clients print the word it sends. It never counts
  what the server did not send: the Running now title counts the
  listed (server-sent) agent rows, and the Agents screen reads its
  role tallies from `agents_summary` and its project tallies from
  `capacity.by_project`, never from row counting.
- The schema-13 agent fields travel parsed, and the screen-safe
  phrase `activity` prints in three places: the Running now `DOING`
  cell, the agent view doing line, and the Agents screen DOING column
  (each falls back to the empty dot on older servers). The starter
  `started_by`, the
  long-runner verdict `typical_s` and `long`, and the
  `agents_summary` counts render on the Agents screen; Running now
  keeps its current columns and title.
- Unknown fields are ignored (the additive-only rule in
  `05-dashboard-api.md` section 4), missing fields deserialize
  as null or absent and render as the no-reading wording in
  section 1.1, and no field is renamed on the way to the screen.
- A quota provider whose reader failed sends `windows: null`
  (and `mark: null`) beside its state, staleness and failure
  note: the TUI reads that as no windows for that provider, so
  the provider draws no meter but keeps a failure-note row
  naming the stale reason and the recorded error, while the
  rest of the snapshot still decodes and the Limits card
  carries the server's note. A failed read never reads as
  healthy: the note row drops the sent `ok` mark, and a
  server-marked stale failure leads with the `old data` word. A
  null `windows` is a failed reading, never an unreachable
  server (section 2.4).
- The fixture is the contract test: `docs/assets/dashboard-fixture.json`
  (schema version 18 in the tree) must deserialize into the model
  with no error and no field silently dropped that a pane shows
  (section 7).

### 2.4 When the API is down, and when the schema changes

Direct read failed (no `korapy` on PATH, a nonzero exit, the
60 s bound hit, the 512 KiB cap hit, or a body that is not
JSON): the TUI keeps its last good screen, names what failed in
the Home title bar (and once in the agent view header) with the
last-good age, and retries on the poll timer with a capped
backoff (the poll interval doubling to at most 30 s, reset on
the first success). It never blanks the panes, never shows a
zero fleet as truth, and never exits on a failed poll; only the
sentence changes, never the numbers. Before the first success
there are no panes to keep, so the screen reads an honest empty
instead: the header names the failure with the live retry
countdown (the same doubling backoff the scheduler waits: one
interval after the first miss, doubling to at most 30 s), the
body says what to do in one line, and the list-fallback lines
stay out; `--plain` prints the same sentence and exits 3. A
failed `/v1/version`, `/v1/peek` or `/v1/timeline` decode never
drives the reachability footer: those routes degrade their own
pane, backoff or fallback instead. The footer
always distinguishes three states in words: ok (with the as-of
age), direct-read failed (with what failed and the last-good
as-of time), and schema warning (below). Those sentences are
reused as the status line feed-state segment through the same
builder, never duplicated. Degraded state is
shown, never hidden behind a spinner, mirroring the
`/v1/health` rule. After three missed polls the panes dim
(amber) but nothing blanks: dimmed data is still data, and the
footer says so.

Schema change, detected two ways and handled before rendering:

1. At startup, and again whenever a snapshot's `schema_version`
   differs from the last one seen, the TUI reads
   `GET /v1/version` and compares `api` and `schema_version`
   against the pair it was built for (API 1, schema 18 after
   T0, named as constants in `constants.rs`).
2. `api` different from the built-for major: the TUI refuses to
   render fleet data, shows this TUI was built for API 1, the
   server reports API N in the footer, and keeps polling the
   version route only. A new API major is a cutover (AGENTS.md:
   one version of each runtime, no side by side dialects), so
   the TUI is rebuilt against it, never taught two majors.
3. `schema_version` newer than built for: the TUI renders what
   it can (additive fields are ignored by contract) under a
   schema newer than this TUI footer warning, and names the
   upgrade route (`make tui`, section 7). Older: the footer
   reads server schema older than this TUI, and any pane whose
   expected section is absent shows the no-reading wording
   instead of guessing. A missing expected section is a warning,
   never a fabricated pane.

Exit behavior of the TUI process itself: `q` on Home and
`Ctrl-C` anywhere exit 0 with the terminal restored (raw mode
and the alternate screen are torn down on every exit path except
SIGKILL, which cannot be caught, including a panic hook and a
SIGTERM/SIGHUP/SIGINT watcher that exits with 128 plus the signal
number, so a crash or a TERM/HUP/INT kill never leaves a broken
terminal). A usage
error (an unknown flag, a non-numeric `--poll-s`,
`--connect-timeout-s` or `--read-timeout-s`, or a non-loopback
`--addr`) exits 4 at startup
before the UI loop starts, matching the korapy exit code
convention that 4 is configuration or usage. An unreachable
server, including at startup, is not an exit at all: section
2.4 above keeps the program up and retrying. `--plain` (or a
stdout that is not a tty) prints the Home view once as plain
lines and exits 0, or exit 3 when the direct read fails.
The TUI has no other exit codes in version 1 because it decides
nothing else a script branches on.

### 2.5 Words: the web's table, plus a few of the TUI's own

All screen words live in one module (section 6, rule 7), and a
test compares its keys with the web's words table
(`src/korapy/web/next/words.js`, `AGENT_STATUSES`, `STAGES`,
`NEEDS_YOU_KINDS`, plus the Home and shell sentences). Reused
from the web, unchanged:

- Agent statuses: `running` (output within the quiet threshold:
  a heartbeat newer than the bound, a command fact on a live row,
  or a transcript event newer than the bound on a live unit),
  `quiet` (a live unit with a stale heartbeat, no command fact, and
  no transcript event newer than the bound, still present), `lost`
  (process gone, no exit recorded), `failed` (exited with an
  error or timed out), `ended` (exited cleanly). The word comes
  from the server (T0); the TUI prints it beside its glyph and
  never computes it.
- Needs-you kinds in title words, derived from the key exactly
  as the web's `kindTitle` derives them: `Decision`,
  `Agent lost`, `Agent failed`, `Stuck`, `CI failed`,
  `Limit blocked`, `Doctor`. No new word.
- Merge-refusal words (ticket 2312): `Merge refused` for the
  refusal kind (the brief kind `merge-refused`), `Merge refusals
  (N)` for the block heading, and `reason (N refusals)` for the
  row title. The kind keeps the needs-you diamond and tone.
- `Nothing needs you.` for the empty list, plus the rest of the
  verdict sentence.
- `Loop running, next pass in 65 min` (whole minutes), `Loop
  running, next pass due now` for a wait at or past zero, and
  `Loop paused` / `Loop frozen` for the shared loop wording (frozen
  wins over paused).
- `data as of HH:MM:SS, N s ago` for freshness, and `old data`
  beside a card whose reading the server marked old.
- `Snapshot read failed (<detail>); showing data from 40s.`
  for a failed direct read with data (the compact age, and the
  one `failure_reason` text: a missing `korapy`, an exit code,
  the 60 s bound, the 512 KiB cap, or the first non-JSON line),
  and `Snapshot read failed (<detail>); retrying in N s.` for
  the failure before the first read, where N counts down to the
  next retry instead of naming the bare interval. The fleet
  never reads `Cannot reach the server`: that sentence belongs
  to no fleet state, and only a remote-host row (a later ticket,
  not version 1) could ever read `unreachable`.
- `Wrong token: this server answered 401.` for a 401 answer
  from the loopback peek, timeline or version route.

Ban on screen: `stale`, `stalled`, `active`, `live`, `unheld`,
`confirmed`, `claimed`. These words describe registry or board
internals, not what the operator sees; the TUI never prints
them, including inside composed sentences. (The ban covers the
screen, not this doc, which must name the list to enforce it.)

Ledger words, used nowhere on the web: the Home titles
(`Needs you`, `Running now`, `Limits`, `Peek`, each with its
count in the top border), the column heads (`KIND`, `REF`,
`TITLE`, `AGE`, `NEXT STEP`; `STATUS`, `ROLE`, `DOING`;
`NAME`, `READING`, `NOTE`), `why` and `do` labelling the detail
line, `Pipeline` naming the counts strip, and `Next starts`
heading the empty-fleet next-start list in Running now.
Nothing else invents wording: a new screen word needs a
ticket that names it.

TUI-only words, used nowhere on the web: `following` (a peek
pinned to the selected row and scrolled to the tail),
`scrolled, N above` (a pinned peek parked off the live tail),
`paused, G to follow` (peek held while the selection moves),
`ended` (a finished agent's peek: never followed, never held),
and `terminal too small` (section 5).

Meters are neutral and change tone only from a state the server
sent (a quota fraction colors against the allowance tick the
snapshot carries; a meter with no reading stays neutral, never
red by guess). No emoji, no spinners, no animation anywhere.

### 2.6 No saved copies

Version 1 keeps no saved copy of any snapshot on disk. The
fleet is one direct read away (about 0.8 s wall), so a cached
fleet would buy nothing and cost a second resolver for the same
fact; the TUI writes no files of its own in version 1 (no
config, no cache, no history, section 7). Before the first
successful read the screen shows the failure sentence with the
live retry countdown (section 2.4), never numbers from an
earlier run. The `--no-saved-copy` flag, the `--verbose` saved
mark, and the `KORAPY_TUI_NO_SAVED_COPY` variable are gone with
the copies (a test pins their absence). The `korapy doctor`
`tui-saved-copy` row stays as is: with nothing writing copies
it checks an empty dir and passes, so removing it is a later
cleanup, not this ticket.

## 3. Key map

Version 1 keys (the whole set; the hint bar lists them, generated
from the one key table in section 6, rule 3):

| Key | What it does |
| --- | --- |
| `q` | back out one level; quit on Home (restores the terminal first); on the Agents screen, back Home |
| `Ctrl-C` | always quit at once (restores the terminal first) |
| `a` | open the Agents screen from Home (does nothing on Agents) |
| `s` | on the Agents screen, cycle the table sort (running longest first, ticket, project, role); the sort label sits in the bottom border |
| `S` | on the Agents screen, reverse the sort (ties keep snapshot order) |
| `j`, `k`, Down, Up | move the selection by one row; counts work (`5j`) |
| `gg`, `G` | first row, last row |
| `Ctrl-d`, `Ctrl-u`, PgDn, PgUp | half a screen down, half a screen up |
| `Tab`, `Shift-Tab`, `h`, `l` | on Home, move pane focus (Running now, Needs you, Limits, Peek); at 80 to 119 columns a first `Tab`/`l` on the Limits pane opens the Limits overlay over the below-the-fold rows instead (the next `Tab` moves on, `Esc` closes it); quiet on the Agents screen, which keeps the one focus |
| `Enter` | open the modal popup over a dimmed Home: one popup with both merged for a needs-you item with an agent row; a decision, stuck, failed or doctor item opens the popup; a limit item parks on Limits (`Enter limits`); where Enter does nothing the hint bar names no Enter; an agent row opens the popup, and `Enter` inside an agent popup opens the full-screen agent view; an Agents-screen row opens the popup for the row (`Esc` closes it, `Enter` inside opens the agent view) |
| `1`–`9`, `d`, `o` on a Decision | pick an option row (`1`–`9`, showing `Answer <ref> with option N? Enter send, m note, Esc back` under the rows), open the discuss box (`d`, asking under its own marker while `needs-decision` stays) or the own-answer box (`o`); while a send is in flight the rows arm nothing (only `Esc` still acts); an `Enter` inside the 250 ms pick window is the same reflex, not a send; `m` on the confirm line opens a note box, sent as the pick plus `--message` (quiet while a send is in flight, when only `Esc` still acts); a ticket carrying `security`, `money` or `public-interface` shows the confirm screen printing why instead (`Enter` never sends `--confirm` on its own; the screen prints the exact command to run elsewhere while stray keys stay quiet) |
| `Enter`, `Ctrl-Enter`, `Alt-Enter` in the box | move the typed text to its confirm line (`Enter`, `Ctrl-Enter`), break the line (`Alt-Enter`); a second `Enter` sends through `korapy answer`, scoped with `--root` to the ops root the snapshot's `fleet_header.ops_root` names when the server stamps one (otherwise the TUI sends from its working directory as before), and toasts the result (`answered <ref> with option N`, `asked on <ref>, still waiting`, `answer failed: exit N: <reason>` naming the command's first error line); a send in flight reads `sending...` in place of the confirm line (no key hints but `Esc back`); a posted answer nudges the waiting agent when the popup named a live row, else the toast says the loop picks it up on the next pass; a failed typed send keeps its draft with its cause (`failed, draft kept (exit N: <reason>)`, corrected to `failed, draft not kept (exit N: <reason>)` when the draft save itself fails); a refused post on a decision whose repo has no configured project reads `cannot answer from here: open the ticket (exit N: <reason>)`, carrying the failed send's cause after the ticket action (`y` copies the ticket URL) |
| `Esc` in the popup | step back (confirm line, then the text box with the draft kept, then help in place, then the closed popup), else close overlays and the agent view; never quits |
| `L` | open the same popup straight on its Log tab (on a Needs you or Running now row, an Agents screen row or a search result; inside the popup, jump to the Log tab) |
| `y` | yank the shown ticket's URL, never sending (the ticket URL the server sends, else the dashboard URL under the polled address; on an agent row, the row's ticket route under the polled address): inside tmux through `tmux load-buffer -w -` on a worker thread (needs tmux 3.2 or newer with `set-clipboard` set), else through an OSC 52 send; a toast bottom-right names the outcome (`copied ticket URL, 42 chars`, `copy sent, terminal did not answer`, `copy failed: <reason>`), success 2 s and error 4 s, a new toast replacing the old; a ticketless row flashes instead of copying |
| `Y` | yank the selected ticket's reference (`repo#n`): the needs-you cursor's ref, else the selected agent row's; in the popup, the shown ref; a missing ref flashes like a missing URL |
| `q` | close the popup, back out one level elsewhere, quit on Home |
| `p` | pin or unpin peek to the selected row (`following`, else `paused, G to follow`); on the Agents screen, open the peek below the table (120x40 and up) and pin follow |
| `za` | fold or unfold the ended rows |
| `gn`, `ga`, `gp` | on Home, jump to Needs you, Running now, Peek (`n` stays `next match` as in vim); quiet on the Agents screen, which keeps the one focus |
| `/` | incremental search, highlights and jumps, never hides rows; `n` / `N` next / previous match; each hit is a warn+reverse badge (the current hit also underlined), the prompt shows the kept position in text-2 or `no match` in err |
| `:` | command line: `:q`, `:theme dark|light|auto`, `:ascii`, `:agents`, `:help`, and a go-to query such as `:42` with fuzzy candidates |
| `r` | refetch the snapshot, the peek and the timeline now: the next snapshot poll goes out at once ahead of the interval, the header's data-as-of refreshes on the answer, and the selection, the peek and the focus stay where they are |
| `?` | heavy-boxed help popup over the dimmed Home (three columns at 120, two at 80, one under 60; key rows grouped per mode under warn heads with the prose wrapped full-width, scrollable with `j`/`k`/`g`/`G`/`Ctrl-d`/`Ctrl-u` under the pinned glyph legend and the `colour: ...` detection line), generated from the same key table as the hint bar; `Esc` returns when opened inside the Enter popup |

The full-width Needs-you hint bar omits `r refetch` for room at 80
columns (the Enter verb and the yank pair stay instead); `r` still
refetches with Needs-you focus, and every other bar, the compact
bar and `?` name it.

Later, each with its own ticket when a user asks for it (none is
in version 1, and version 1 code must not half-build them):
full vim-style counts beyond `j`/`k`, sort by a chosen column, a
text filter over the agent list, mouse support (click to select,
wheel over the peek pane), and copying the peek lines over ssh.

Kept out of version 1: Alt chords, function keys, `Ctrl-s`,
`Ctrl-q`, `Ctrl-z`, and mouse capture. `n` is never repurposed:
it stays `next match` as in vim.

The redesign changes no key: the ledger reuses the whole map.
`Tab` (`h`/`l`) moves pane focus and the heavy underline follows
it, marking the one focused pane, except at 80 to 119 columns
where a first `Tab`/`l` on the Limits pane opens the Limits
overlay over the below-the-fold rows instead of moving focus
(the next `Tab` moves on, `Esc` closes it); `j`/`k` move the
reverse-bar selection and the detail line follows it, and scroll
the Limits window where Limits holds focus (the overlay, the
stacked pane and the narrow pane all window from its cursor). The hint bar wording in
the section 5 mockups is generated from this table, not
hand-written, so the two can never disagree.

## 4. Theme and glyphs

Foreground colours only: the TUI never sets the terminal's own
background. The terminal owns its token table below; it no longer
mirrors the web's `tokens.css`, so a web token change can never
recolor the terminal. Body text is the terminal default
foreground, never forced, so the screen follows the user's light
or dark terminal theme under tmux over ssh as well as locally.

Detection, in this order: a non-empty `NO_COLOR` means no colour;
`--color auto|16|256|truecolor` picks the depth (`auto` reads
`COLORTERM`: `truecolor` or `24bit` is truecolor and anything
else, tmux over ssh included, is the 16 named colours; the 256
palette only when asked for by the flag); at truecolor and 256 the
theme comes from `--theme`, then `COLORFGBG` (a light background
picks the light tokens), then an OSC 11 background query (100 ms
timeout, `KORAPY_TUI_QUERY_TIMEOUT_MS` to hold the window open
longer in tests (clamped to 60 s), sent before the event loop
starts and only for
truecolor or 256, never eating a waiting keypress; a key typed exactly
mid-reply that continues the reply bytes still reads as reply
text), falling back to dark. At 16
colours and under `NO_COLOR` the theme changes no rendering, so no
query ever runs there. Nothing is persisted: every launch
re-reads the flags and the environment. The `?` help overlay ends
with the detected line (`colour: 16 (COLORTERM unset), theme
dark`), so the operator sees what was picked.

Semantic tokens (dark truecolor / 256, light truecolor / 256,
16-colour, what carries the meaning under `NO_COLOR`):

| Token | Dark | Light | 16-colour | Under `NO_COLOR` |
| --- | --- | --- | --- | --- |
| `you` | `#c792ea` / 177 | `#8a3fb8` / 97 | magenta bold | `◆` + word + bold |
| `err` | `#ff6b6b` / 203 | `#c62828` / 160 | red | `✕` + word |
| `warn` | `#f0b429` / 214 | `#9a6700` / 94 | yellow | `▲` + word |
| `ok` | `#5fd38d` / 78 | `#1a7f37` / 29 | green | `✓` or `●` + word |
| `accent` | `#56c8e8` / 80 | `#0b6e99` / 24 | cyan | heavy rule or box + bold |
| `idle` | `#8a8f98` / 245 | `#6e7781` / 243 | default + DIM | `○` + word + DIM |
| `text` | the terminal default (never forced) | the terminal default (never forced) | default | the word |
| `text-2` | `#b4b9c2` / 250 | `#57606a` / 240 | default + DIM | the word + DIM |
| `text-3` | `#8a8f98` / 245 | `#6e7781` / 243 | default + DIM | the word + DIM |
| border focused | `accent` + bold (heavy `━`) | `accent` + bold (heavy `━`) | cyan + bold | heavy `━` + bold |
| border unfocused | `#4a5059` / 239 | `#c4c9d0` / 251 | default + DIM | thin `─` + DIM |

16-colour mode never uses ANSI colours 0, 7, 8 or 15 (colour 8
is the background on some themes, so text drawn in it vanishes);
text is never forced to white. The 256 indices are fixed per tone
above, never derived at runtime: the grey tiers sit on the grey
ramp (232 to 255), so no token lands on 231 (pure white) or a
beige, pinned by tests. The selection bar is the reverse of a neutral row with
the glyph cell keeping its hue; a search hit is warn reversed
(reverse plus underline under `NO_COLOR`). A recommended option
reads ok bold with `★` (the word "recommended" under `NO_COLOR`
or `--ascii`).

Every status glyph is paired with its word; a glyph never stands
alone. The ASCII set (`--ascii`, or automatically for a
non-UTF-8 locale or `TERM=linux`):

| Status | Unicode | ASCII |
| --- | --- | --- |
| running | `●` | `*` |
| quiet | `◐` | `o` |
| lost or failed | `✕` | `x` |
| ended | `○` | `-` |
| held (paused loop, held ticket) | `‖` | `=` |
| needs you | `◆` | `!` |
| ok | `✓` | `v` |
| warning | `▲` | `^` |

Ledger and meter marks, same fallback:

| Mark | Unicode | ASCII |
| --- | --- | --- |
| thin rule and junctions | `─` `┬` `┴` `┼` `│` | `-` `+` |
| heavy rule and junctions | `━` `┷` `┝` `┥` | `=` `+` |
| box corners | `┌` `┐` `└` `┘` `├` `┤` | `+` |
| empty age | `·` | `-` |
| truncation | `…` | `~` |
| meter fill and tick | `█` `░` `╎` | `#` `.` `:` |

Box-drawing and `●◆▲` are East Asian ambiguous width: on a
terminal that renders them wide the columns drift, and `--ascii`
is the way out. All width math uses display width (section 8,
#1403). A zero-width-joiner family emoji measures 2 columns in
display width but some terminals draw 4, so a row carrying one
can drift; `--ascii` is the way out (ticket 1547).

## 5. Layouts

The ledger rules from section 1.1 hold at every width. Home
stacks three full-width panes top to bottom at every width:
Running now first, Needs you second, Limits third under both
(80x24 is the floor for the full Home). Running now and Needs
you always keep a body floor of rows (four at the wide width,
three from 80 columns up, two and one below 80 where the
60-to-79 tier fits all three panes as before); unfocused Limits
keeps its chrome with the scroll count naming the hidden rows,
rows when focused. One pane scrolls at a time under the one
focus rule, with `j`/`k` reaching every row; below 60
columns every row becomes two lines (ref, kind and age on the
first line, the title on the second). 120x40 adds a NEXT STEP
column to Needs you, DOING to Running now, a NOTE column (and
the disk and github rows) to Limits, the Peek pane below the
three tables, and the `merged` and `starts today` strip items.
At 80 to 119 columns a first Tab (or `l`) on the Limits pane
opens the Limits overlay over the below-the-fold rows (the next
Tab moves on), and Esc closes it. Under 40x12 the TUI shows only
`terminal too small: needs 40x12, has WxH` with the real size,
and still quits cleanly on `q` and `Ctrl-C`.

All width math uses display width: box-drawing and `●◆▲` are
East Asian ambiguous width (section 4), so a terminal that
renders them wide drifts the rules and `--ascii` is the way out.
Every bordered line below is exactly its stated width; the
title, verdict, chip, strip and hint lines are unboxed and only
need to fit.

80x24 Home, Needs you focused (the cursor row reads in the
fixed detail line under the table; text keeps no attribute, so
the reference shows it plain and the bar lives in the
words-and-attributes contract, section 4):

```
 host-1  data as of 19:42:16, 3 s ago         ● Loop running, next pass in 3 min
 ◆ 7 things need you (2 running, 1 waiting, 1 held).
 ▲ 2 tickets wait on a limit   ▲ 1 reading too old to trust   ‖ 1 ticket held
pipeline: queued 2 │ blocked 1 │ working 2 │ in review 1 │ fixing 1 │ shipping 1
┌─ Running now (4) ──┬────────────────────┬───────────────────┬────────────────┐
│ STATUS             │ REF                │ ROLE              │            AGE │
├────────────────────┴────────────────────┴───────────────────┴────────────────┤
│ ✕ lost               repo-a#41            worker                         50m │
│ ● running            repo-b#7             worker                         20m │
│ ● running            repo-a#42            reviewer                       30m │
└─ ○ 1 ended, za to unfold  +2 more ───────────────────────────────────────────┘
┏━ Needs you (7) ━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━┓
│ KIND            │ REF               │ TITLE                          │   AGE │
┝━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━┷━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┷━━━━━━━┥
│ ◆ Decision        repo-a#38           Choose a cache layout                · │
│ ✕ Agent lost      repo-a#41           Sync the board twice               16m │
│ ✕ Agent failed    repo-a#40           Land the dashboard fix              5m │
│ why An Options block asks for a decision: 3 options, one recommended.  do A… │
┗━ +4 more ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┛
┌─ Limits ─────┬───────────────────────────────────────────────────────────────┐
│ NAME         │ READING                                                       │
├──────────────┴───────────────────────────────────────────────────────────────┤
└─ 7 more below ───────────────────────────────────────────────────────────────┘
 q quit Tab panes a j/k move Enter details y yank / search : command ? help
```

80x24 with `--ascii` (heavy underline `=`, meter tick `:`,
truncation `~`):

```
 host-1  data as of 19:42:16, 3 s ago         * Loop running, next pass in 3 min
 ! 7 things need you (2 running, 1 waiting, 1 held).
 ^ 2 tickets wait on a limit   ^ 1 reading too old to trust   = 1 ticket held
pipeline: queued 2 | blocked 1 | working 2 | in review 1 | fixing 1 | shipping 1
+- Running now (4) --+--------------------+-------------------+----------------+
| STATUS             | REF                | ROLE              |            AGE |
+--------------------+--------------------+-------------------+----------------+
| x lost               repo-a#41            worker                         50m |
| * running            repo-b#7             worker                         20m |
| * running            repo-a#42            reviewer                       30m |
+- - 1 ended, za to unfold  +2 more -------------------------------------------+
+= Needs you (7) =+===================+================================+=======+
| KIND            | REF               | TITLE                          |   AGE |
+=================+===================+================================+=======+
| ! Decision        repo-a#38           Choose a cache layout                - |
| x Agent lost      repo-a#41           Sync the board twice               16m |
| x Agent failed    repo-a#40           Land the dashboard fix              5m |
| why An Options block asks for a decision: 3 options, one recommended.  do A~ |
+= +4 more ====================================================================+
+- Limits -----+---------------------------------------------------------------+
| NAME         | READING                                                       |
+--------------+---------------------------------------------------------------+
+- 7 more below ---------------------------------------------------------------+
 q quit Tab panes a j/k move Enter details y yank / search : command ? help
```

120x40 with Peek open (the column layout: the new `NEXT STEP`,
`DOING` and `NOTE` columns; the Peek pane under the three tables
with the tail following; and a ruled strip of pipeline counts
under the verdict):

```
 host-1  data as of 19:42:16, 3 s ago                                                 ● Loop running, next pass in 3 min
 ◆ 7 things need you (2 running, 1 waiting, 1 held).
 ▲ 2 tickets wait on a limit   ▲ 1 reading too old to trust   ‖ 1 ticket held
 pipeline: queued 2 │ blocked 1 │ working 2 │ in review 1 │ fixing 1 │ shipping 1 │ merged 1 │ 4 of 50 starts today
┌─ Running now (4) ─────┬──────────┬───────────────────────────────────────────────────────────────────────────┬───────┐
│ STATUS    │ REF       │ ROLE     │ DOING                                                                     │   AGE │
├───────────┴───────────┴──────────┴───────────────────────────────────────────────────────────────────────────┴───────┤
│ ✕ lost      repo-a#41   worker     waiting on checks                                                             50m │
│ ● running   repo-b#7    worker     running the board sync                                                        20m │
│ ● running   repo-a#42   reviewer   reviewing the dashboard patch                                                 30m │
│ ✕ failed    repo-a#40   worker     running the checks                                                             1h │
└─ ○ 1 ended, za to unfold  +1 more ───────────────────────────────────────────────────────────────────────────────────┘
┌─ Needs you (7) ─┬───────────────────┬───────────────────────────────────────────┬───────┬────────────────────────────┐
│ KIND            │ REF               │ TITLE                                     │   AGE │ NEXT STEP                  │
├─────────────────┴───────────────────┴───────────────────────────────────────────┴───────┴────────────────────────────┤
│ ◆ Decision        repo-a#38           Choose a cache layout                           ·   Answer on the ticket.      │
│ ✕ Agent lost      repo-a#41           Sync the board twice                          16m   Resume it, or release the… │
│ ✕ Agent failed    repo-a#40           Land the dashboard fix                         5m   Fix the cause and resume,… │
│ ▲ Stuck           repo-a#44           Board says review, no pull open               30h   Open the ticket's timelin… │
│ ✕ CI failed       repo-b#5            Ship the quota tile                           50m   Fix the failing checks, t… │
│ ‖ Limit blocked   repo-a#41           Sync the board twice                            ·   Free the limit or wait fo… │
└─ +1 more ────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
┌─ Limits ─────┬────────────────────────────────────────────────────────────────────────────────────────────┬──────────┐
│ NAME         │ READING                                                                                    │ NOTE     │
├──────────────┴────────────────────────────────────────────────────────────────────────────────────────────┴──────────┤
└─ 6 more below ───────────────────────────────────────────────────────────────────────────────────────────────────────┘
┏━ Peek: running the board sync (following) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┓
┝━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┥
│ Older lines are in the session file.                                                                                 │
│ 19:40:00 says     curve summary written                                                                              │
```

Agents screen (`a`, `:agents`): the ruled table from section
1.3 at 120x40 and 80x24, pinned from the fixture under
`tui/tests/screens/agents-*.txt` and read against the
maintainer's table (ticket, project, role, started-by, running,
title) instead of a drawn mockup. The 80x24 screen drops
`MODEL`, `DOING` and `STARTED BY` by the section 1.3 order and
keeps the sort, the folded ended line and the hint bar; under 60
columns the rows go two-line.

Help overlay (`?`, generated from the key table, same source as
the hint bar):

```
+------------------------------------------------------------------+
| Help: every version 1 key (Esc closes, never quits)              |
|  q back / quit on Home   Ctrl-C quit   j/k/Up/Down move (5j)     |
|  gg/G first/last   Ctrl-d/u half screen   Tab/h/l pane focus     |
|  Enter open   p peek follow   za fold ended   gn/ga/gp jump      |
|  / search n/N next/prev   : command   r refetch   ? this help    |
+------------------------------------------------------------------+
```

Empty state (text from `plan.next`): the Needs-you pane reads
`Nothing needs you.` and the Running-now pane lists the next
starts the plan section names under a `Next starts` head, so an
empty fleet still tells the operator what comes next.

Degraded state: after three missed polls the panes dim (amber)
but nothing blanks and no row is dropped; the title bar reads
`Snapshot read failed (<detail>); showing data from 40s.` with
the last-good age (the compact age), and the first successful poll restores the
as-of title with no residue.

## 6. Architecture rules (for implementers)

1. Threads without an async runtime: an input thread, a fetch
   worker holding the poll and peek timers, and a 1 Hz ticker,
   all feeding one channel; the main thread owns the terminal
   and the app state.
2. `update(&mut App, Event) -> Vec<Effect>` is pure: no IO, no
   clock read (time arrives inside events).
3. One key table maps (mode, key) to an action; the hint bar and
   the help overlay are generated from it.
4. Selection is by agent id, not row index, and a worker and a
   reviewer on one ticket are two rows (the peek request carries
   `role`).
5. Rendering is pure functions over `&App`, `&Theme`, `&Glyphs`,
   with one `layout` module mapping size and peek state to areas.
   Every free-text server field passes through the one `clean`
   sanitiser, which strips control bytes and scrubs absolute home
   paths to `~` as a second line of defence behind the
   server-side labels.
6. A guard, a panic hook and a SIGTERM/SIGHUP/SIGINT watcher
   restore raw mode, the alternate screen and the cursor on every
   exit path except SIGKILL, which cannot be caught.
7. All screen words live in one module, and a test compares its
   keys with the web's words table.
8. Rendered-buffer snapshot tests at 80x24, 120x40, 60x20 and
   40x12, in unicode, ASCII and `NO_COLOR`, committed as text
   files with a bless switch; each status cell asserts glyph and
   word text, not only a style.
9. Built-for constants are checked by a Python test against
   `serve.API_VERSION` and `snapshot.SCHEMA_VERSION`.
10. The TUI spawns at most three subprocess shapes: `tmux`
    (`load-buffer -w -`, then `show-options -gv set-clipboard`
    only after a `load-buffer` success) on `y` inside tmux through
    the one injected clipboard seam, `korapy` (`answer` with
    its argv, then `resume` with its argv for the nudge) on the
    answer flow through the one injected answer seam, and
    `korapy snapshot --json` on every poll through the one
    injected direct seam (`tui/src/snapshot_run.rs`); a Python
    test pins the spawn allowlist.

## 7. Build rules

`tui/Dockerfile` (base image pinned by digest recorded after a
real pull), `tui/.dockerignore`, the Makefile targets and
`tui/target/` in `.gitignore`, with `target` added to the dist
test's copy-ignore; the build context is `tui/` with the fixture
plus the web words and home files brought in as named build
contexts; the Rust build runs with at most two jobs and a
BuildKit cache mount for the registry only, through the host test
lane when the lane switch is set and with no lane queue by default;
the crate target dir is deliberately not cached, so a build can
never reuse compiled artifacts (or test binaries) from another
worktree's sources: every image build compiles its own COPY'd
sources from scratch, and cargo's mtime freshness has no foreign
artifacts to trip on. An earlier keyed-cache design was dropped
because every source change added a full new target directory to
the builder cache with nothing scoped to reclaim it, while the
cache bought almost nothing: a cold `make tui` compiles
everything (measured 84s end to end), a source change costs that
once, and an unchanged tree is a layer-cache hit (measured about
6s end to end). A cross-tree check (an image built from this tree,
whose Dockerfile carries no target mount, while other worktrees'
cache entries sat in the builder cache) ran the same test count as
host `cargo test` for this tree (332 lib plus 20 bin, 352 total);
the build-stage image is 2.05GB (toolchain plus its own target
dir; only the release binary leaves the image via `make tui`); the registry mount stays shared because crates are
content-addressed downloads; the `make tui` Docker fallback
(inside `korapy.tuibuild`) and the image stage of `make tui-check`
pass the same build contexts, pinned equal by a test;
`cargo test --offline --locked` after the first fetch;
`make tui-check` also runs `cargo fmt --check` and clippy with
warnings as errors, plus the image's own test stage when Docker is
available, so the container suite gates TUI work, and each TUI
ticket pastes its `make tui-check` output in its `## Review`; the wheel and the
sdist contain no `tui/` member (a test); only the latest TUI image is kept:
the `make tui` Docker fallback and the `make tui-check` image stage record
the image ID the tag pointed to before the build and remove that ID after
the retag, because one
build would otherwise leave a 2 GB toolchain layer set behind on the host.
A person's `make tui` builds natively with cargo when it is on PATH (DOCKER=1 forces the Docker build), with no lane queue unless `LANE=1` opts in.
The reference-copy rule
(section 9) stays an explicit review check; never copy any
private project's code or text.

Install: building and installing are separate steps, and
installing is an approval gate. The approved install copies the
built binary to a directory already on the operator's PATH
(`~/.local/bin/korapy-tui`, the directory the runtime
installers already use), with the version it was built for shown
by `korapy-tui --version` (the crate version plus the API and
schema pair it was built against, rendered from the `constants.rs`
built-for constants with no separate string). One approval covers one
install of one built binary on one host; a rebuilt binary is a
new install. The install is a file copy and nothing else: no
systemd unit, no change to any home config, no `system-deps.toml`
entry. Running the fleet needs a `korapy` binary on PATH (the
fleet is one subprocess away); peek, timeline and the version
check need a running `korapy serve` on the same host (or
`--addr` naming another loopback serve), and without one those
panes read their own miss while the fleet reads on. Removal is the
reverse file operation, with no state to clean: the TUI writes
no files of its own in version 1 (no config, no cache, no
history).

Gating, stated plainly so a reviewer can hold the line:

- `make check` (format check, type check, suite on 3.11 and
  3.14) does not build or test the TUI, and the pre-push hook's
  green-matrix proof is unaffected. The TUI is not part of the
  Python package: the implementing tickets must prove the wheel
  korapy builds contains no `tui/` files.
- `make tui-check` is the Rust gate, run by whoever touches
  `tui/`, named in the sub-project README section and in each
  TUI ticket's acceptance. In order it runs `cargo fmt --check`,
  clippy with warnings as errors, and the host test suite (all
  offline and locked), then the image's own test stage
  (`docker buildx build --target build`, through the host test
  lane when the lane switch is set) so the container suite gates TUI work. Without Docker on
  the host the image stage prints a skip note and the gate passes
  on the host suite; with Docker installed but its daemon
  unreachable the image stage fails. The gate ends with the pty
  smoke test (`tests/test_tui_smoke.py`, skipped without the
  built binary): a TUI change is not done until the built binary
  has been run on a pty, because only the smoke test exercises
  the real terminal takeover. CI may add it as a separate
  opt-in job; it must not join the default matrix until a
  maintainer decides the TUI is load-bearing.
- `docs/commands.md` and `docs/configuration.md` do not change:
  the TUI adds no korapy verb, flag, setting or exit code. Its
  own flags (`--addr`, `--poll-s`, `--connect-timeout-s`,
  `--read-timeout-s`, `--stream` is not in version 1, `--plain`,
  `--ascii`, `--theme`) are documented in section
  8's tickets and in `tui/README.md` when it lands, not in the
  korapy reference. `README.md` (the front door) changes only if
  the pitch or quickstart gains the TUI; the design expects no
  README change, and the implementing PR that first makes the
  binary reachable says why in its Review section.

## 8. Ordered implementation tickets

T0 is Python; T1 through T6 are Rust. T2, T3, T4 and T6 run in
parallel after T1 (each stays in its own module, its own key
group and its own `App` sub-struct, so parallel tickets do not
share code); T5 follows T2 (search and the `:` line need the
focus and motion code). Call counts count the running TUI's
direct reads plus its HTTP calls; test call counts are zero external calls unless a
ticket says so. Every ticket ends with `make check` green (the
Python gate, untouched) plus `make tui-check` green once ticket
T1 creates it, and no ticket changes a public korapy interface
(a verb, setting, schema or exit code) unless it says so.

The ruled-ledger Home (this redesign, #1401) follows in this
order: #1402 (the server sends the pipeline counts and the
decision options), #1403 (the table helper with display-width
math and the ASCII map), #1404 (the Home ledger layout on the
helper, re-blessing the home, search and goto screens), #1405
(the narrow widths and `--plain`: stacked tables, two-line
rows, the Limits overlay). The Decision detail and answer
tickets build on the detail line next. The Agents screen
(#1541) builds on the helper in its own module, touching the
Home layout as little as possible: the table, its sort, the
`a` / `:agents` entry, `--plain agents`, the screens and this
doc. #2171 (below) moves the fleet off HTTP onto the direct
read; the T0-T6 text stays as the history of what was built,
and where it names the old fleet path it says so.

- **T0 (Python, the status word).** The server sends one status
  word per agent row: `snapshot` gains the `running` / `quiet` /
  `lost` / `failed` / `ended` word the web's `agentStatus`
  computes today, built by the one pure function both views
  already import, and `SCHEMA_VERSION` becomes 11. Tests: the
  word matches the web classifier on every fixture row; the
  built-for Python test in section 6, rule 9 pins API 1,
  schema 11. Call count: 0.
- **T1: the skeleton.** Every module stubbed with the structure
  in section 6 (the client, the model, the layout, the key
  table, the words), the loopback HTTP client (section 2.2) with
  `GET /v1/version`, `GET /v1/snapshot` (ETag aware; the fleet
  half of this client was replaced by the direct read in #2171) and
  `GET /v1/peek`, the `tui/Dockerfile` and Makefile targets,
  and the contract test. Tests: the fixture deserializes with
  every pane fact intact (schema 10 reads, schema 11 reads once
  T0 lands); an unknown field is ignored; a missing section
  reads as the no-reading value; mutated fixtures pin the
  degraded shapes (a section replaced with `{"error": ...}`,
  `attention` and `plan` in their `unknown` string shapes, an
  `idle_s` of `unknown`); fake-server tests bind `127.0.0.1` port
  `0`, assert the bound address is loopback, and pin the down,
  401 and schema-warning footer states (the 304 state went away
  with the direct read in #2171) (`tests/suiteguard.py` guards
  only the Python suite, so the Rust tests pin loopback themselves);
  the built-for Python test pins the constants. Call count: 1 version call at
  startup, then 1 snapshot call per poll; the tests make 0
  external calls.
- **T2: Home, motions, focus, help.** The title bar, verdict,
  chip line, data-problem lines, Needs-you and Running-now
  panes, the full motion set (`j`/`k` with counts, `gg`/`G`,
  `Ctrl-d`/`Ctrl-u`, PgDn/PgUp), pane focus (`Tab`,
  `Shift-Tab`, `h`/`l`), `Enter`/`Esc`/`q`/`Ctrl-C`, the `za`
  fold, the `gn`/`ga`/`gp` jumps, and the `?` help overlay with
  the hint bar, both generated from the key table. Tests: key
  handling drives the app state without a terminal; render
  tests over the fixture model at 80 and 120 columns pin the
  verdict sentence, the old-reading wording, and snapshot order
  in the list. Call count: T1's count plus 0.
- **T3: peek.** `GET /v1/peek` on focus for the selected
  ticket and role, plain text with control and escape bytes
  stripped, pane scrolling, `p` follow versus held, `Esc` back
  to the list, the no-ticket and `not-available` wordings, and
  one refetch on `r` while peeked. Tests: a fake peek endpoint
  pins the text passthrough, the clamp (a `last` above the cap
  is the server's clamp, asserted on the request the client
  sends), the no-ticket wording and the `not-available`
  wording; render tests pin the narrow-terminal stacking. Call
  count: 1 peek call per selection or explicit refresh, 0 per
  poll.
- **T4: limits line, pipeline counts and data-problem lines.**
  The chip line's `limits.verdict[]` chips with one `so_what`
  sentence per metered card, the pipeline counts from the
  tickets stages, and the data-problem lines for unreadable
  sources. Tests: fixture renders pin every Home line; a
  mutated fixture with an `{"error": ...}` section pins the
  data-problem line and the dimmed degraded state after three
  missed polls. Call count: unchanged (no new route).
- **T5: search, the `:` line, `--plain`, `--ascii`,
  `--theme`, NO_COLOR and the README.** Incremental `/`
  search with `n`/`N` (highlights and jumps, never hides rows),
  the `:` command line (`:q`, `:theme dark|light|auto`,
  `:ascii`, `:help`, go-to queries), `--plain` (or stdout not a
  tty) printing Home once as plain lines (exit 3 when the
  direct read fails), `--ascii` with its automatic
  fallback, theme detection through `COLORFGBG`, and
  `tui/README.md` (created here: what it is, `make tui`, the
  keys, the install pointer). T5 follows T2. Tests: search and
  command-line
  tests drive the app state; rendered-buffer snapshots in
  unicode, ASCII and `NO_COLOR` at every section 6 size, each
  status cell asserting glyph and word text. Call count:
  unchanged.
- **T6: release export, `--version`, dist and wheel checks.**
  `--version` rendering the crate version plus the API and schema
  pair it was built against from the `constants.rs` built-for constants
  (no separate string), proof the korapy wheel and sdist
  contain no `tui/` member (a test in the Python suite), and
  the install documented in `tui/README.md` as a
  maintainer-approved file copy (the ticket documents it; it
  does not install anything on any host). T6 runs in parallel
  with T2 to T4 after T1. Tests: `make tui` and `make
  tui-check` pass on a clean checkout in Docker; the
  wheel-contents check runs in the Python suite; a Rust test asserts
  `--version` output equals the `constants.rs` constants. Call count: 0
  (the build calls no korapy API; the first image pull is the
  only network the build ever needs, UNVERIFIED until T6 runs
  it).
- **#2171: the local fleet reads directly.** The fleet moves off
  `GET /v1/snapshot` onto one direct read per poll (`korapy
  snapshot --json` through the injected `snapshot_run` seam: 60 s
  bound, stdin closed, 512 KiB cap, the one `failure_reason`
  text); the saved-copy fleet feed goes away entirely
  (`--no-saved-copy`, `--verbose`, `KORAPY_TUI_NO_SAVED_COPY`
  with it), and a failed direct read names what failed with the
  last-good age, never bare numbers and never a server. Tests:
  the API-absent draw, the API-killed stability frame, and the
  failure-sentence wording (frame tests over `note_direct_failure`
  plus worker tests through stub `korapy` programs, 0 external
  calls); the spawn-allowlist test grows to the three shapes.
  Call count: 1 direct read per poll, 0 HTTP calls per poll
  (version, peek and timeline keep their routes). The remote-host
  `unreachable` rows are a later ticket, not this one (#2222 tracks
  the rows; #2234 decides the read source).

Review gate for every TUI ticket: a separate reviewer reads the
diff against AGENTS.md and this doc, asked one question (does
the TUI format only what the snapshot sends, derive nothing,
make no outside-world call, and stay inside the opt-in gate),
with the reference-copy rule
in section 9 as an explicit check. Findings follow the fix in
place or file rule in AGENTS.md.

## 9. Repository rules

This repository is public, and the TUI sub-project follows every
repository rule as written (AGENTS.md, Nothing personal, ever):

- No names, usernames, emails, hostnames, IP or tailnet
  addresses, home paths, private repositories, their tickets, or
  quota numbers tied to a real deployment, in code, docs, tests,
  fixtures, commit messages or PR bodies. Generic stand-ins only
  (`host-1`, `repo-a`, `provider-a`, `~/.local/bin/`,
  `127.0.0.1`). The committed fixture already obeys this and the
  TUI tests reuse it as-is.
- The reference TUI the maintainer uses for another fleet is a
  private reference. Anything adapted from it (layout ideas, key
  habits, the Docker build habit) is rewritten from this
  design, never copied: no source file, comment, string or asset
  is carried over, and no commit or comment names that
  repository. This doc stays generic for the same reason: it
  describes the panes this API needs, not that fleet's screens.
  A reviewer who finds reference-specific wording or code shape
  in a TUI PR treats it as a finding (section 8, review gate).
- Secrets: version 1 reads no token file and sends no header
  (section 2.1); quota payloads beyond usage numbers never reach
  the screen because the API never sends them
  (`05-dashboard-api.md` section 1).
- Commits, hooks and the review gate apply to `tui/` exactly as
  to `src/korapy/`: Conventional Commits, no trailers, never skip
  hooks, tests first, and the separate-reviewer step before any
  TUI PR opens. The Python-only rule is scoped to the Python
  package (section 7); it was never a ban on a second language
  in an opt-in sub-project, and this doc is the record that the
  maintainer chose one deliberately.

## Options:

1. Poll by default, Docker build, opt-in gate: APPROVED by the
   maintainer on 2026-12-02. Home polls `GET /v1/snapshot` every
   5 s, builds in Docker, gates only through `make tui-check`.
2. Stream first, Docker build, opt-in gate: set aside. Makes the
   primary mode depend on a long-lived connection the API design
   treats as an upgrade (section 2.2).
3. Poll by default, host cargo in system-deps.toml: set aside.
   Puts a Rust toolchain on every korapy host for an optional
   screen (section 7).
4. Python curses instead of ratatui: set aside. Reopens the
   maintainer's ratatui decision recorded at the top of this
   doc.
5. Separate repository for the TUI: set aside. Reopens the
   maintainer's in-repo decision recorded at the top of this
   doc.


