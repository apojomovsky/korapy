# 29: korapy wakes its own coordinator

Status: partly built (T1 ships as `wake.py` with `coord wake --check` plus `drive.stage_age_s`, `coord.block_age_s` and `coord.digest_every`: ticket #1364, section 10; ticket 2264 wires the agent, pull-request, branch-job and waiting-ticket signals with `unreadable` fail-closed; T2 to T9 remain). Approved 2026-12-03: option 1 (off by default, the maintainer enables it); section 11 marks it chosen.

Update (ticket 1101): the coordinator role prompt ships with the
code now (`korapy launch --role coordinator`, printable with
`korapy prompts show coordinator`), and `korapy verbs --json` lists
the read surface this role drives with the exit codes it branches
on. The wake starts this role; ticket 1101 defines what it reads.
The wake verb itself (sections 1 to 8) stays PROPOSED.

A coordinator (an agent that watches the fleet, handles escalations,
files tickets, approves what it may and tells the maintainer what it
may not) cannot wake itself. Today the only thing that keeps going
while the maintainer or an interactive agent session is away is the
deterministic part: the loop and the pipeline daemon (doc 22). Judgment
waits, installs wait, and a stalled ticket waits until someone looks.
korapy already has the coordinator's building blocks (`korapy coord`:
the lease and its generation, the logbook, follow-ups, handoff,
`brief`, `events`, `wait`, `ack`); this design adds the waker, and the
rule for when waking is worth it.

Conventions: module, function and file names quoted below were read
from the tree at design time (`coord.py` with `describe`, `acquire`,
`heartbeat`, `release`, `require_current`, `brief` and
`render_brief_text`, `coordevents.py` with `unresolved`, `record` and
`facts_from_attention`, `prompts.py` with `ROLES`, `launch.py` with
`agents.max_time`, `units.py` with `RuntimeMaxSec`, `drive.py` with
`drive.period` and `install-timer`, `settings.py` with the one
resolver). Behaviour not yet implemented is marked PROPOSED; everything
else describes the tree as it stands.

## 0. Scope and non-goals

PROPOSED: one feather-light periodic check (`korapy coord wake
--check`), its trigger set (section 2), its budget guards (section 3),
the one-run-per-wake coordinator launch (section 4), the park states
(section 5), the decide-alone list (section 6), the `korapy upgrade`
prerequisite (section 6), the status and dashboard surface (section 7),
the failure modes (section 8), the fleet-fed invariants (section 9),
and the implementing tickets in order (section 10).

Non-goals: changing what the loop owns (doc 22 stands; deterministic
review, merge, resume and ship work never wakes a model); changing what
a review record means or who writes it (doc 17 stands); a second lease,
journal or event queue (the project-owned building blocks per
`00-design.md` section 2 item 11 stay as they are); a second merge or
reviewer path; triage policy (doc 22 section 4 stands); the notifier's
own transport (this doc only names it as the single outbound channel);
the focus feature's own ordering rules (this doc only consumes them).

Relation to the pipeline docs: doc 22 owns the mechanical stages (one
pure transition function moves a ticket; a coordinator that is away
changes nothing about it). This doc owns judgment wake-ups only: the
check fires exactly when the loop's own rules say the maintainer or a judging
agent must look. The notifier (reserved number 24, planned) is the
single outbound channel this doc's park state and digest write through;
nothing here invents its transport. The focus feature (reserved number
26, planned) is the ordering input the coordinator consumes when it
reorders; nothing here invents its ranks.

## 1. The waker is cheap by construction

PROPOSED: a user timer starts one short check per project,
`korapy coord wake --check`, every `coord.wake_every` (default 20
minutes; a setting, overridable per run through the usual `KORAPY_*`
and flag layers). The check reads local state (the board store,
the journal, the event queue, the pipeline stage records, and the agent
registry) plus the project's own tracker and forge signals (ticket
2264: open pull requests, the default-branch reading, and the waiting
tickets above, each reported with its source and age, and reported as
`unreadable` when unreachable, never as clear). No agent launch and
no model call happen on any path, quiet or not.

The check is one pure function over plain data beside the existing pure
cores (`classify_stuck`, `needs_reprompt`, `severity_rank`,
`pipeline.advance`): for example `wake.decide(snapshot) -> verdict`,
where `snapshot` is the already-read local facts and `verdict` is one
of `sleep`, `wake(triggers)`, or `park(reason)`. The CLI verb only
reads the files, calls `decide`, updates the wake state file, and
either launches one run (section 4) or exits. Exit codes follow the
public table: 0 woke one run (or `--now` did), 1 nothing to judge (the
quiet path, including parked), 2 a wake race was lost (section 8), 4
usage or configuration.

Cost: one process start per period, a fraction of a second of CPU, and
RSS in the tens of megabytes (one SQLite read plus a few JSONL files).
The implementing ticket states the measured wall time and peak RSS on
the reference host and fails when the quiet path exceeds it. One test
runs the quiet path with the network and launch seams replaced by
refusing fakes and fails on any call through them, so the quiet path
can never grow a GitHub or agent call unnoticed.

One fact, one place: `coord.wake_every` is resolved only through
`settings` like every `drive.*` and `quota.*` key, and the wake state
(section 7) lives in exactly one file per project, resolved through
`paths`.

## 2. When to wake

Judgment-tier only. Deterministic work (review dispatch, send-back,
resume on red CI, lows filing, merge of an approved green PR) never
wakes a model: the loop does it (doc 22). The check wakes exactly on:

1. Unresolved coordinator events: `coordevents.unresolved` is
   non-empty (judgment-tier facts the daemon pass already recorded:
   questions, held merges, escalations).
2. A ticket in a waiting pipeline stage past its limit: `in_review`,
   `sent_back`, `verdict_ready`, `merging` or `needs_design` with no
   advance for longer than the stage age (the `drive.stage_age_s`
   rule from doc 22 section 2, read through the same setting, never a
   second copy).
3. A ticket marked stuck or given up: stage `stuck`, or a launch path
   that just applied the `stuck` move (budget spent, fix-round limit
   fired, merge refused).
4. A quota or budget block that has lasted past a limit: the gate or
   the host budget refuses starts for longer than a configured age
   (PROPOSED `coord.block_age_s`, default 3600 seconds), so a
   transient refusal never wakes but a day-long one does.
5. An installed tool older than the merged code: the runtime binary
   the fleet runs predates the tool revision the merged tree names
   (upgrade due, section 6).
6. A design merged awaiting approval: a `needs_design` row whose
   design round finished and whose `needs-decision` entry is still
   open (doc 22 section 4).
7. A periodic digest every `coord.digest_every` (default 6 hours) even
   when quiet, so silence is detectable: the coordinator confirms the
   fleet is healthy, or says nothing happened, on a cadence the maintainer
   can watch.

Ticket 2264 adds seven kinds, evaluated after the seven above, each
carrying its source and age (implemented in `wake.py`):

8. A live agent quiet past `coord.agent_quiet_s` (default 1800
   seconds): silent and idle that long reads as stalled, never as
   working.
9. An open pull request with failing checks, a merge conflict, or no
   live agent and no held board claim past `coord.pr_idle_s`
   (default 7200 seconds): a claimed ticket reads as attended even
   with no registry row for its worker.
10. A default branch reading red, with no age limit: a failed job in
    a run still in progress counts as red (doc 35, section 1). Each
    row names the failing job (its workflow or app, check, head SHA,
    run URL and conclusion) and stamps the read itself fresh; a red
    head with no failing job enumerated still names the repository,
    and a truncated enumeration reports itself unreadable (doc 35,
    section 8, T1).
11. A ticket waiting on the maintainer's decision past
    `coord.decision_wait_s` (default 86400 seconds).
12. A released ticket with nothing started past `coord.unstarted_s`
    (default 86400 seconds), ignoring held and undecided rows.
13. A handled event never acknowledged past `coord.event_ack_s`
    (default 86400 seconds).
14. A signal that could not be read, reported as `unreadable`, never
    as clear: GitHub unreachable, or the board store unreadable.

Each trigger carries its evidence (the event rows, the ticket refs with
their stages and ages, the block age, the tool versions, the design
ref). The `wake` verdict names the triggers; the status verb (section
7) prints them back verbatim.

## 3. Budget guards

A wake spends quota (a model run), so every guard below is a setting
with a safe default, and waking is off until the maintainer turns it
on: PROPOSED `coord.wake_enabled`, default false. `install-timer` is an
explicit step like `drive install-timer` (installing or enabling host
units needs a maintainer's go-ahead per AGENTS.md, so the implementing
ticket files that as a separate step); a pass never installs.

- Batch window: after the oldest trigger the check waits
  PROPOSED `coord.wake_batch_window` (default 10 minutes) before one
  run handles them all, so a burst of triggers wakes once, not once
  per trigger.
- Rate caps: at most PROPOSED `coord.max_per_hour` (default 2) and
  PROPOSED `coord.max_per_day` (default 6) runs; past either the check
  exits 1 and counts the refusal against the counters the status verb
  shows.
- Quota fail-closed: while the provider's quota for the chosen model
  reads low, unknown (per `quota.unknown_blocks`), or unreadable, the
  check skips the wake and records `quota-held`. A wake never spends
  the last of a budget proving the budget is gone.
- Hard wall-clock limit per run: PROPOSED
  `agents.coordinator_max_time` (default follows `agents.max_time`),
  enforced through the same `RuntimeMaxSec` unit property every agent
  run already carries. Nothing else reads the new key; the launch path
  maps it the way `agents.reviewer_max_time` maps today.
- Backoff after an empty run: a run whose handoff reports no trigger
  handled doubles the quiet interval up to the digest cadence, and the
  next digest still fires on time, so a flapping trigger cannot wake
  every period forever.

## 4. The run

PROPOSED: one headless coordinator run per wake, as a normal agent
unit with a new `coordinator` role beside `worker`, `reviewer`,
`triage` and `research` in `prompts.ROLES`. It is pinned to the allowed
model like every agent (profiles, chains, quota gate, admission caps
and the host budget all apply unchanged), so the coordinator is subject
to the same quota and the same ceilings as the fleet it watches.

The run takes the lease first (`coord.acquire`; fencing by generation
through `require_current` on every write, so two coordinators never
both believe they are current), reads `korapy coord brief`, handles the
triggers named in the wake verdict within its permission list
(section 6), writes a handoff, releases the lease, and exits. A run
that finds nothing left to judge still writes the handoff (saying so)
before it releases: the next instance starts from the logbook, never
from memory.

Brief contents (what `coord brief` already returns, unchanged in
shape): the lease status, the newest handoff, the open follow-ups, the
last N logbook entries (`--entries`, default 30), the snapshot
attention rows, the fleet summary, the PRs waiting on the maintainer, the
unresolved event rows, and the rules path. PROPOSED size cap: the
rendered text brief is capped at 24 kilobytes, truncated oldest entries
first, with lease, handoff, events and follow-ups never truncated
below one row each; `--entries` still selects how many entries feed the
cap. The cap is asserted by a test with an overgrown journal.

Prompt: the run renders a built-in `coordinator` prompt template
(overridable beside the existing per-role overrides) layered over the
project's standing rules (`agents.overlay.md`, today's `RULES_PATH`):
the coordinator's permission list from section 6, the approval gates it
must never cross (designs need approval, public interfaces, defaults,
installs it is not authorised for, anything that spends
maintainer-only approval per AGENTS.md), the fencing rule (re-check the
generation before every write), and the handoff rule (end every run
with what it decided and why).

## 5. Park and resume, until out of work

The check ends in exactly one of four states, evaluated in this order
on every tick (pure, over the same snapshot as section 1):

1. `awake`: triggers are present and the caps allow a run. Wake once
   (section 4), then sleep until the next tick.
2. `asleep`: work remains (live agents, or eligible tickets the loop
   is moving) and the check found nothing to judge. Sleep until the
   next tick. The common case costs one quiet check.
3. `parked-human`: everything actionable is blocked on a maintainer
   decision (`needs-decision` open on every trigger, or the quota
   fail-closed from section 3). Park and notify through the notifier
   design once, with the blocked list; further ticks stay parked and
   send nothing more until the list changes.
4. `parked-empty`: no eligible tickets, no live agents and nothing
   blocked on the maintainer. Log once (`parked: nothing to watch`),
   then keep the timer but let each check exit 1 at once: cheap,
   silent, still ticking.

A fleet that is both empty and maintainer-blocked reads
`parked-human`: that park is evaluated first, so the maintainer hears
once what waits on them instead of the fleet going silent.

A fresh trigger wakes again from either park state on the next tick: a
new event row, a stage crossing its age, a decision clearing, quota
recovering, or the digest cadence landing. A park never needs a person
to restart it; clearing the cause is the restart. The first tick after
a park exit logs `resumed: <cause>` so the journal shows the round
trip.

## 6. What the coordinator may decide alone, and what it never does

Per action (the permission list the prompt in section 4 carries):

- Release or hold a ticket (`stuck` to `sent_back` on a cleared
  decision, or a fresh `hold` while asking): alone, when the decision
  record or the ticket's own options name the outcome.
- Send a ticket back to the worker with findings or red-CI names:
  alone, through the loop's own send-back (the coordinator orders it;
  the loop executes it per doc 22).
- Answer a worker's question: alone only when the ticket's own options
  carry a recommended choice; otherwise record the question and route
  it to the maintainer.
- File follow-up tickets (lows, splits, hygiene notes the loop's rules
  name): alone, through the tracker interface with the section 2
  idempotency rules from doc 22.
- Reorder by the focus feature: alone for the mechanical reordering,
  never for changing what focus means (the focus design owns the
  ranks; the coordinator only applies them).
- Run the upgrade verb: alone only through `korapy upgrade` below,
  never by installing anything itself.

What always needs the maintainer: designs (approval per doc 22 section
4), public interface changes, new dependencies, defaults it is not
authorised for, installs outside `korapy upgrade`, anything that spends
maintainer-only approval, and `priority:urgent` (the maintainers'
alone, never set by the loop or the coordinator).

PROPOSED prerequisite, `korapy upgrade` (one verb, safe by
construction): quiesce the loop (hard pause, the freeze path), wait for
the in-flight pass to end, install the merged tool revision, verify
(imports, `korapy doctor`, a dry plan against the merged tree), resume
the loop, and roll back to the previous revision on any failed
verification. The coordinator must be able to call it (it is the only
install path the coordinator may use), and every call is logged to the
journal with the from and to revisions. No silent installs, no partial
resumes: a failed verification leaves the old revision running and the
loop resumed.

## 7. Observability and control

PROPOSED `korapy coord wake` verbs, all per project (`--project` or
`KORAPY_PROJECT`, like every `coord` verb):

- `--check`: the periodic tick from section 1. Reads local state,
  runs `decide`, updates the wake state file, wakes at most once.
- `--status`: the last check (time, verdict, triggers or park reason),
  the last wake (time, triggers, run outcome from its handoff), why,
  the next due time for the check and for the digest, and the counters
  against the caps (runs this hour, runs today, refusals). All from
  the one wake state file; exit 1 when waking is disabled, 4 on a bad
  flag combination.
- `--now`: force one wake now (same guards as `--check` except the
  cadence; the caps and the quota fail-closed still apply).
- `--pause` / `--resume`: stop waking without uninstalling the timer
  (the check exits 1 naming the pause), and start again. The pause is a
  file beside the wake state, like the drive pause file.

The dashboard's home screen shows the coordinator's state in the same
words the status verb prints: `asleep, next check in 14 min`, `awake:
handling 2 events`, `parked: waiting on you`, `paused`, `disabled`.
The timer-stopped case reads `timer stopped` (section 8). The
notifier's `needs the maintainer` list is the single outbound channel: the
coordinator never messages the maintainer any other way.

## 8. Failure modes

- Two wakes overlapping: the second loses the single-instance lock
  (exit 2, like the drive pass) or loses the lease race (`LeaseHeld`
  maps to exit 2); the loser records `race-lost` and exits. No double
  run, ever.
- A run that dies: its heartbeat lapses, the lease reads free
  (`dead-pid` or `stale-heartbeat`), and the next check sees the
  expired lease, re-queues the unhandled triggers from the last wake
  state, and wakes again. Nothing is lost but the dead run's
  unwritten handoff, which the re-queue names.
- A run that loops: the unit's `RuntimeMaxSec` kills it
  (`agents.coordinator_max_time`), and the per-day cap bounds the
  retry loop. A run killed this way records `killed: wall-clock` in
  the wake state so the next check backs off instead of hot-looping.
- A quota-exhausted provider: the check fails closed (section 3) and
  the status reads `quota-held` with the blocking provider and reset.
  No wake spends what is gone.
- The timer stopped: `korapy doctor` carries a `coord-wake-timer` row
  (fail when the timer is not enabled while waking is enabled, warn
  when the last check is older than twice `coord.wake_every`), and the
  dashboard shows `timer stopped` in the coordinator state. Enabling
  without the timer is a configuration the doctor names, not a silent
  no-op.

## 9. Invariants and self-healing

PROPOSED: the fleet is fed by data, not by memory. One declared
invariant table in the project config (`[[coord.invariant]]` rows in
`korapy.toml`, one row per invariant) states what "fed" means; a pure
evaluator beside the existing pure cores checks it on events and on
the timer; a bounded self-heal runs first with no agent; a wake whose
prompt is generated from the violated invariants runs second; the
notifier design (doc 24) runs third when a violation outlives a second
threshold.

Each row names: the invariant `name` (one of the six below, fixed in
code like the admission rules; an unknown name is a configuration
error, exit 4); the `grace_s` it may stay violated before it counts
(per-name default below); the `heal` action (`none`, or the one named
action in version one; an unknown action is exit 4); and
`escalate_after_s` (default PROPOSED `coord.notify_after_s`, 7200
seconds). The predicate threshold and `grace_s` are always distinct:
the threshold names when the condition holds, and `grace_s` names how
long it must hold before it counts as a violation. Thresholds that are
not graces come from the settings each
invariant names; every key below is resolved only through `settings`
like every `drive.*` and `quota.*` key, and every refusal or release
lands one journal line naming the invariant and its evidence.

The evaluator is one pure function over plain data, for example
`invariants.evaluate(snapshot, table, now) -> [violation]`, where the
snapshot is the already-read local facts (live units with the expected
durations recorded at launch, held and startable tickets with labels
and areas, linked pulls with idle ages, the disk reading, the day-cap
spend) and each violation carries its name, its start time and its
evidence. Tests inject fakes at the production seams; no test touches
the network, a launch, or a model.

The first set:

1. `slots_held_work`: free slots exist while startable held work
   waits, and the existing pure admission core (`admission.admit`)
   over the same inputs plus the host budget reading would admit a
   start: `evaluate` calls that core and never re-derives the verdict,
   so a later admission change cannot disagree with the drive pass.
   Evidence: the free slots and the waiting held refs. Heal:
   `release-held-lows` (below). Default `grace_s` 600.
2. `review_wait`: a ticket waits on a required review longer than
   PROPOSED `coord.review_wait_after_s` (default 43200 seconds). The
   shape of a required review is owned by the follow-up design on
   required reviews; until it lands the default above applies to the
   waiter age. Evidence: the ticket ref and the waiter age. Default
   `grace_s` 0 past the threshold. Heal: `none`.
3. `pr_idle`: a linked pull request shows no update for longer than
   PROPOSED `coord.pr_idle_after_s` (default 7200 seconds). Evidence:
   the pull ref and the idle age. Default `grace_s` 0 past the
   threshold. Heal: `none`.
4. `worker_overtime`: a live unit runs past twice its expected time.
   Expected is the dispatch's stated duration, recorded at launch
   through one helper on the launch path (the review-budget
   expectation for reviewer runs, the launch plan's estimate
   otherwise), so the snapshot only reads what launch wrote. A unit
   with no recorded expectation never fires this invariant. Evidence:
   the unit id with run time against expected. Default `grace_s` 900
   past the twice line. Heal: `none`.
5. `disk_low`: free disk under the floor, reusing the existing
   `disk.min_free_gb` and `disk.min_free_pct` readings (whichever trips
   first, the same reading the doctor uses). Evidence: the free
   gigabytes and percent. Default `grace_s` 300. Heal: `none`.
6. `day_cap`: the day spend passes PROPOSED `coord.day_cap_warn_pct`
   (default 80 percent) of `drive.max_starts_per_day` while startable
   work still waits. Evidence: the spent and allowed counts with the
   waiting refs. Default `grace_s` 0; it fires once per calendar day
   per invariant (the episode is keyed on the invariant name, not on
   the waiting set's contents, so queue churn starts no new episode).
   Heal: `none`.

Evaluation runs on events and on the timer, never on a nightly cron: a
pull request merged, an agent unit exited, a ticket changed state, and
the section 1 tick each call `evaluate` over the fresh snapshot. The
section 2 trigger kinds stay the wake vocabulary; the implementing
ticket maps each violation past grace onto the existing verdict shape
with its evidence, adding no second wake path.

Order per violated invariant past grace: self-heal first (in-process,
no agent, only where the row names a heal), then a wake whose verdict
and brief carry the violated invariants with their evidence and whose
prompt is generated from them (T4), then one notification through the
notifier's per-key regime (doc 24 section 2, with the
`notify.min_interval_s` floor in section 3) when the violation is
still present after `escalate_after_s`. Dedup is split: the evaluator
owns the episode (once per day per invariant for `day_cap`, one open
violation otherwise), and repeat suppression inside an open episode is
the notifier's own per-key regime (doc 24 section 2, with the
`notify.min_interval_s` floor in section 3), which the wake calls
instead of re-notifying. A cleared invariant sends the
notifier's recovery line and is forgotten; a re-appearing cause starts
a new episode.

Self-heal for `slots_held_work` (`release-held-lows`): release held
tickets of the low priority class whose area labels overlap nothing in
flight, reusing the area overlap helper from doc 18 (no live claim and
no open linked pull on another ticket overlaps the candidate's areas);
when the conflict radar from doc 28 ships, also require no file overlap
with in-flight work, else area labels alone decide. Candidates carry
the hold label (`board.hold_label`) and `priority:low`; each release
removes the hold through the loop's own outbox (one batched write)
with one journal line naming the invariant, the ticket, the per-pass
count and the per-day count, so either bound reads off the line.
Bounded per pass (PROPOSED `coord.self_heal_max_per_pass`,
default 3) and per day (PROPOSED `coord.self_heal_max_per_day`,
default 10, counted beside the wake state). Never: a ticket carrying a
protected label (PROPOSED `coord.protected_labels`, default
`design`, `security`, `public-interface`); a pass whose default-branch
reading is red or unreadable (unknown counts as unreadable, fail
closed like the drive gate for fresh starts; the skip records
`self-heal-held: red-branch` or `self-heal-held: branch-unreadable`).
Exit codes are
unchanged; releases count in the pass summary beside the other
self-heal counts.

## 10. Implementation tickets, in order

Each is one agent of work with its own tests: fake clocks, a fake
process table, an injected lease and injected quota readings. No
systemd, no network, no model. The cost line in T1 is the per-check
budget every later ticket must keep.

- T1: the pure `decide` plus the `--check` reader. All seven trigger
  kinds from section 2 over canned snapshots, the four verdicts from
  section 5 in order, and the quiet-path test with refusing network
  and launch fakes. Acceptance: every trigger fires once with its
  evidence; the quiet path exits 1 with no call through either fake;
  wall time and peak RSS recorded as the per-check budget.
- T2: the invariant table plus the pure evaluator. `[[coord.invariant]]`
  rows (`name`, `grace_s`, `heal`, `escalate_after_s`) with load
  validation, and `evaluate` over canned snapshots for all six
  invariants from section 9. Acceptance: each invariant fires once with
  its evidence; a quiet snapshot violates nothing; an unknown name or
  heal refuses at load with exit 4; the evaluator runs with refusing
  network and launch fakes and calls through neither. The `review_wait`
  case is provisional on the follow-up required-reviews design landing:
  it pins only the default threshold above until that design fixes the
  predicate shape.
- T3: the event hooks plus the self-heal. Evaluation on a merged pull
  request, an exited unit, a changed ticket and the timer tick; the
  launch path records the stated duration through one helper for
  `worker_overtime` (a unit with none recorded never fires); the
  `release-held-lows` heal inside the pass with its per-pass and
  per-day bounds, the protected labels, and the red-or-unreadable
  branch refusal. Acceptance: each event re-evaluates over the fresh
  snapshot; bounds refuse with both counters on the journal line; a
  protected ticket, a red branch and an unreadable branch each release
  nothing, each with its recorded reason; the order per violation is
  self-heal, then wake, then notifier past `escalate_after_s` through
  a fake notifier seam.
- T4: the generated wake brief. Violated invariants past grace render
  into `coord brief` inside the existing 24-kilobyte cap (lease,
  handoff, events and one follow-up still never truncate, then one row
  per violation), and the coordinator prompt template renders the
  violation list with evidence. Acceptance: a wake verdict names each
  violated invariant; the brief carries each with its evidence; an
  overgrown journal still fits the cap with the truncation order kept.
- T5: the guards. `coord.wake_enabled` default false, the batch
  window, `coord.max_per_hour` and `coord.max_per_day`, the quota
  fail-closed (low, unknown, unreadable), and the empty-run backoff.
  Acceptance: disabled wakes nothing; a burst wakes once; caps refuse
  with counters; each quota state skips with `quota-held`; an empty
  handoff stretches the quiet interval without moving the digest.
- T6: the run path. The `coordinator` role in `ROLES` with its prompt
  template and override, profile pinning through the launch path,
  lease acquire plus generation fencing on every write, the handoff on
  exit (including the found-nothing handoff), and the 24-kilobyte
  brief cap with its truncation order. Acceptance: a wake launches
  exactly one unit in the coordinator role on the pinned model; a
  fenced write with a stale generation refuses; an overgrown journal
  brief fits the cap with lease, handoff, events and one follow-up
  intact.
- T7: park and resume. The two park states, the log-once rule, the
  notify-once rule through a fake notifier seam, and the resume log
  line on the first tick after a park exit. Acceptance: an empty fleet
  parks with one log line and silent ticks after; a maintainer-blocked
  fleet notifies once with the blocked list and stays silent until the
  list changes; each fresh trigger resumes with `resumed: <cause>`.
- T8: the upgrade verb. Quiesce, wait, install, verify (imports,
  doctor, dry plan), resume, roll back on failed verification, and the
  journal line with both revisions. Acceptance with fakes: a green
  verify resumes on the new revision; each red verify resumes on the
  old revision; a kill mid-install still resumes; every call logs.
- T9: status, `--now`, `--pause`, doctor and dashboard. The wake state
  file shape, the status fields (last check, last wake, why, next
  due, counters), the pause file, the `coord-wake-timer` doctor row,
  and the home-screen state strings from section 7. Acceptance: status
  after a scripted sequence prints the scripted times and counters;
  `--now` wakes under caps and refuses past them; the doctor fails
  naming the timer when waking is enabled without it. The status
  fields gain the invariant list (violated rows with ages) and the
  self-heal counters from section 9.

## 11. Options

One policy pick, chosen by the maintainer on 2026-12-03 (under 60
characters per line):

Options:
1. off by default, maintainer enables it (recommended, chosen)
2. on by default once the timer is installed
3. digest only: wake for the 6h digest, never for triggers
