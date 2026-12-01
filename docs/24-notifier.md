# 24: a small notifier that tells the maintainer only what needs them

Status: design, awaiting maintainer approval (no product code ships with this doc).

The maintainer learns about decisions, stalls and failures only when
they ask the coordinator. Push would fix that, but the lesson from an
earlier bot for another fleet is that a chatty bot is worse than none:
every routine event trained the maintainer to ignore it. This design
keeps the criteria deliberately tiny, makes the dashboard's attention
list and the notifier read from one source, and gives the maintainer
volume controls with a kill switch.

Relation to the pipeline docs: doc 22 owns the mechanical stages, the
stalled-stage alert row in the snapshot drive section
(`stalled_alert_key`) and the `needs-decision` label flow; this doc only
consumes them. Doc 29 owns judgment wake-ups and names this number as
its single outbound channel: park states notify through this design,
never around it. The dashboard's attention band (section 5) is the same
list this design pushes; nothing here changes what it shows.

The bot is a new one created by the maintainer. No code and no bot
account is reused from any private project.

Conventions: module, function and file names quoted below were read
from the tree at design time (`coordevents.py` with `unresolved`,
`record` and `ack`, `ATTENTION_TO_EVENT` and `DEFAULT_JUDGMENT_ATTENTION`;
`dashboard.py` with `attention`; `decision.py` with `record`,
`decision_line` and `find_recorded`; the `korapy decision record` verb;
`settings.py` with its registry and `quota.unknown_blocks`; `paths.py`
with one resolver per path; doc 22 with `drive.stage_age_s` and
`drive.max_fix_rounds`). Behaviour not yet implemented is marked
PROPOSED; everything else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: one `Notifier` interface (section 1) with a stdout adapter
for tests and a Telegram adapter first; the notify criteria (section
2); the volume controls (section 3); the secrets rule (section 4); the
shared source with the dashboard (section 5); and the implementing
tickets in order (section 6).

Non-goals: changing what the loop owns (doc 22 stands), what a wake-up
is (doc 29 stands), the event queue shape (`coordevents` stands), the
decision record shape (`decision.record` stands), or the dashboard
panels; ntfy and any later adapter (each arrives behind the same
interface, never a new one); a webhook or any inbound server (answers
arrive by long poll, section 1); replying to the maintainer in chat
(the notifier sends outward and records answers; conversation stays
where it is).

## 1. The interface and its adapters

PROPOSED: one interface, two functions beside the existing pure cores:

- `send(text, options=()) -> receipt`, where `options` is an ordered
  tuple of option strings and `receipt` carries the transport's
  message id plus the dedupe key from section 2.
- `poll(cursor) -> (answers, cursor)`, where each answer carries a
  message id, the chosen option index, and the responder tag the
  transport reports.

What the maintainer reads is rendered by pure functions over plain
data: `select(items) -> [notification]` picks the notifiable rows from
the shared list in section 5, and `render(notification) -> (text,
buttons)` builds the message text and the numbered option buttons. The
send path only reads files, calls `select`, `render`, and at most one
transport call; the answer path only maps an answer onto one
`decision.record` call (section 2). Exit codes follow the public table:
0 sent (or an answer recorded), 1 nothing to send (empty, muted,
quiet hours, or capped: a gate said no), 3 the transport is
unreachable, 4 usage or configuration.

One seam per tool: the Telegram adapter owns exactly one injectable
HTTP function, for example `post_json(url, payload)`, used for both
`sendMessage` and `getUpdates`. Tests inject fakes there; no test
touches the network, per the suite guard. The adapter never shells
out, never calls `gh`, and never imports the tracker or the forge: it
is handed rendered text, not ticket objects.

Adapters:

- stdout (ships first, for tests and headless runs): prints the text
  with numbered options to stdout and reads the answer line from a
  given reader (stdin on a real run). Every golden test in section 6
  runs through this adapter.
- Telegram (the first real adapter): `sendMessage` with an inline
  keyboard, one button per option, numbered in the text with the
  recommended option marked (section 2). `callback_data` carries only
  the message id and the option index (opaque, within the transport's
  size limit): no ticket refs, no decision text, no secrets. Answers
  arrive through long-poll `getUpdates` with a stored cursor: no
  inbound port, no public URL, nothing to serve. A newer option list
  for the same message id supersedes the old one; tapping a stale
  button answers nothing and reports which message is current.
- Later adapters (ntfy and others) implement the same two functions.
  A second interface for a second transport is a bug, even when the
  two agree today.

## 2. What notifies, and what never does

PROPOSED: exactly two categories push. Everything else is pull: the
on-demand digest and the dashboard (below) show it.

(a) A decision needs a human: one message per `needs_decision` item
(the question rows of the shared list in section 5). The message
carries the ticket ref, the question in one line, the numbered options
taken from the ticket's own options, and the recommended one marked.
Tapping an option records the answer exactly as a comment would: the
answer path calls the existing `decision.record` in-process with the
chosen option text, reusing its idempotency (the file slug from
`find_recorded`, the whole-line comment check from `decision_line`,
then label removal and the logbook entry). No second decision writer:
a tapped answer and a typed `korapy decision record` of the same option
land the same record, and a retry of either posts nothing twice.

(b) The fleet cannot make progress, each with its evidence, each
deduplicated by a key of `(category, ref, state)` beside the event
queue's own `(kind, ref, state)` dedupe:

1. the loop stopped or failing (a drive pass error row or a stopped
   timer the doctor names);
2. every provider chain exhausted (the quota gate reads exhausted on
   all chains; unknown providers follow `quota.unknown_blocks`);
3. the host out of budget (the host budget refuses starts);
4. a ticket stuck past the stalled-stage limit (stage `stuck`, or a
   snapshot row whose `stalled_alert_key` is set with an age past
   `drive.stage_age_s`).

A key notifies once, then stays silent for PROPOSED
`notify.min_interval_s` (default one hour) no matter how many passes
re-report it. When the key clears, one recovery message goes out
(`recovered: <category> <ref>`), and the key is forgotten. Silence
between the first message and the recovery is the feature: a stuck
ticket sends two messages total, not one per pass.

(c) Nothing else pushes. Merges, reviews, new PRs and routine events
never notify; the digest covers them on demand: PROPOSED `korapy
notify digest` prints the shared attention list plus the newest routine
rows (merges, reviews, digest cadence from doc 29 section 2 item 7)
and exits 0, and the dashboard attention band shows the same list.
A maintainer who wants the news pulls it; the notifier only pushes
what blocks on them.

## 3. Controls

Every control below is a setting resolved only through `settings`
like every `drive.*` and `quota.*` key, and every refusal exits 1 and
counts against the counters the status output shows:

- PROPOSED `notify.enabled`, default false, is the kill switch:
  waking is off until the maintainer turns it on, and false keeps
  today's ask-the-coordinator behavior with sends refusing at once.
- PROPOSED `notify.quiet_hours`, default `23:00-07:00` local: sends
  inside the window wait for the window's end (decisions included;
  the digest stays readable). The window is one setting in one place,
  read by the send path and reported by the status output.
- PROPOSED `notify.muted`, default empty: per-category mute
  (`decision`, `stuck`, `quota`, `budget`, `loop`). A muted category
  reads as nothing to send, never as an error.
- PROPOSED `notify.max_per_hour` (default 10) and
  `notify.max_per_day` (default 30): past either, the send exits 1
  and counts the refusal. Caps count sends, not digest reads.
- PROPOSED `notify.min_interval_s` (default 3600): the per-key
  resend floor from section 2.

Every sent message is logged: one line per send (time, category, key,
message id, outcome) beside the journal, so the maintainer can audit
volume without re-reading chat. Bodies are built only from ticket
refs, questions and options (section 1), which carry no secrets by
construction; the token and the chat id never appear in a body and
never in the log (section 4).

## 4. Secrets

Secrets are never settings: the bot token and the chat id live in one
host file resolved through exactly one helper in `paths` (PROPOSED
`notify_credentials_path`, defaulting under the config dir), with
mode 0600. The send and poll paths read it at call time and keep no
copy; the value is never stored, never logged, and never leaves the
host except toward the transport. A missing or unreadable file refuses
the send with exit 4 (configuration), naming the path but nothing in
it. The public repository contains no ids: no token, no chat id, no
bot name. The leak scan asserts the tree carries no token-shaped
secret, like every other secret the tree refuses.

## 5. One source with the dashboard

PROPOSED: the notifier and the dashboard read the same derived list,
and neither invents its own. Today's `dashboard.attention` is already
that derivation: a pure function over the unresolved event rows from
`coordevents.unresolved` plus the last recorded doctor run, yielding
`needs_decision` (the question rows), `ready_to_merge`, `research`,
and `doctor_failing`. The notifier consumes exactly these inputs plus
the snapshot's stalled rows from doc 22 (which already feed the event
sync): decision messages render from `needs_decision`, progress
messages from the failing and stalled rows, and the digest prints the
whole list. A cause the dashboard cannot show, the notifier cannot
push: new causes arrive as new `coordevents` kinds synced through
`record` (with the `(kind, ref, state)` dedupe), never as a second
queue beside it, and never as a notifier-only query. The dashboard
band and the digest are therefore the same list the notifier would
push, readable at any time without spending a message.

## 6. Implementation tickets, in order

Each is one agent of work with its own tests: a fake transport behind
the one HTTP seam, canned attention rows, a fake clock. No network, no
bot, no model. The cost line in T1 (messages per cause) is the volume
budget every later ticket must keep. The ticket that lands the
`notify digest` verb and the `notify.*` settings updates
`docs/commands.md` and `docs/configuration.md` in the same PR, per the
docs-freshness rule.

- T1: the pure `select` plus `render`. Every `needs_decision` row
  selects once with its ref, question, numbered options and marked
  recommendation; each progress cause from section 2 selects with its
  evidence; routine rows never select. Acceptance: canned rows render
  the specified text and buttons; a routine-only list selects nothing
  and exits 1; the per-cause message count is recorded as the volume
  budget.
- T2: the stdout adapter plus `korapy notify digest`. The adapter
  prints text with numbered options and reads one answer line; the
  digest prints the shared list with routine rows and exits 0.
  Acceptance: a scripted decision round-trips through stdout with a
  fake reader; the digest output matches the dashboard band rows for
  the same canned input.
- T3: the Telegram adapter and the answer path. `sendMessage` with
  the inline keyboard through the injected seam; `getUpdates` long
  poll with a stored cursor; tapping maps onto one in-process
  `decision.record` call with the option text. Acceptance with fakes:
  one tap records exactly the comment a typed record would post
  (whole-line check, label removal, logbook); a stale button answers
  nothing and names the current message; no call passes the refusing
  network fake except through the seam.
- T4: the controls. `notify.enabled` default false, quiet hours
  deferral, per-category mute, the hourly and daily caps with
  counters, `notify.min_interval_s` per key, and the one-line-per-send
  log. Acceptance: disabled sends nothing; a muted category exits 1;
  caps refuse with counters; a re-reported key stays silent inside the
  interval; each send appends exactly one log line with no secret in
  it.
- T5: secrets and the doctor row. `notify_credentials_path` through
  `paths`, read at call time, mode 0600, missing file exits 4 naming
  the path; a `notify-credentials` doctor row (fail when enabled
  without readable credentials, warn on a group- or world-readable
  file); the leak scan extended to the new path. Acceptance: each
  state reports as specified; the scan fails on a token-shaped
  fixture.
- T6: the shared source and recovery. Notifier and `attention` agree
  on canned inputs (a test feeds both and diffs the lists); one
  recovery message per cleared key; the sent-state file shape and its
  pruning beside the queue's own pruning. Acceptance: identical lists
  for identical inputs; a cleared key sends exactly one `recovered`
  line; a re-appearing key notifies anew.

## 7. Options

One open transport pick for the maintainer (under 60 characters per
line, one recommended):

Options:
1. long-poll getUpdates, no inbound port (recommended)
2. webhook receiver behind korapy serve
3. plain-text replies instead of buttons

