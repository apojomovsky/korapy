"""One ticket's progress timeline: real times, per-round rows, check results.

The dashboard's status log shows one ticket as twelve fixed steps;
the snapshot alone leaves many of those times unknown. This module is
the server half: a pure core over plain data plus the production
bundle assembly behind ``GET /v1/timeline``.

``build_timeline`` takes one bundle of plain data (tests fake every
source) and answers ``{schema, ref, title, as_of, steps, events,
truncated, partial}``. Every field says where it comes from:

* ``filed`` from the tracker's created time (``TrackerItem.created_at``;
  unknown when the tracker never surfaced one);
* ``ready`` from the first wait recorded in the drive journal (skip
  codes ``blocked``, ``hold``, ``branch-green``, ``load``, ``cap``,
  ``area``) to the first take that led to work (a held claim, a
  journal start with a later worker or pull, a worker start, or the
  pull's open time when nothing earlier is known);
* ``taken`` from the take that produced the running worker or pull
  (the latest productive take), even after the claim is released
  (the journal's start and release events survive the release);
* ``worker`` from the agent registry (started, ended, outcome) with
  the resume count from the journal's ``worker-resume`` events, the
  configured resume budget, and the next try inside the backoff
  window;
* ``pull`` from the pull's open time (``PullRequest.opened_at``) and
  its state;
* ``review`` and ``fixes`` from the review records, one sub-row per
  record (verdict, time, reviewer as ``reviewer rN``, finding counts);
* ``ui_review`` is ``na`` unless the ticket title requires it
  (see ``uireview.requires_ui_review``), and ``unknown`` until a
  record kind exists (korapy records only the pass, never a
  rejection, so the step stays ``unknown`` while it waits);
* ``checks`` from the check rollup for the open pull's head
  (``PullRequest.checks_state``), cached per head SHA with one paced
  forge read per refresh;
* ``approved``, ``merged`` and ``closed`` from the records and the
  tracker (merge time from the tracker's pulls listing; the close
  reason when the tracker has one, else the board's word).

What korapy cannot know is ``unknown``, never invented: a missing
created time, a missing pull read, checks never read, records never
written. Twelve steps in the fixed ``STEPS`` order; at most
``MAX_EVENTS`` folded events (waits fold by code, reviews never
fold); when a timeline's UTC days turn over, the first dated row
and every row whose day differs from the previous dated row's carry
``date`` (the ISO day) beside ``at``, so a day-crossing timeline
still reads with its dates; every string through the shared
external-text cleaner,
capped, with agent ids rendered as ``worker N`` and ``reviewer rN``
and no unit name, session path, claim host, absolute path or user
name ever emitted. ``partial`` is true while a cold cache is still
filling the forge-fed parts (created time, pull discovery, checks)
in the background, so a first view answers instantly with those
steps unknown instead of blocking. The exception is a ticket no
local source knows: telling a tracker-only ticket from an unknown
one costs one synchronous tracker read, so that first view waits
out the tracker (never the forge) and still answers ``partial``.
"""

import datetime
import os
import re

from korapy import (
    admission,
    board,
    coord,
    coordevents,
    drivestate,
    launch,
    needsyou,
    projects,
    registry,
    repomaps,
    reviewrecord,
    settings,
    tickets,
    trackers,
)
from korapy import tracker as tracker_iface
from korapy import uireview
from korapy.github import readcache

#: The timeline document version, carried as ``schema``.
TIMELINE_SCHEMA = 1

#: The twelve progress steps, in display order.
STEPS = (
    "filed",
    "ready",
    "taken",
    "worker",
    "pull",
    "review",
    "fixes",
    "ui_review",
    "checks",
    "approved",
    "merged",
    "closed",
)

#: Every state a step may carry.
STATES = ("done", "now", "waiting", "failed", "skipped", "na", "unknown", "next")

#: At most this many characters in any step detail or event text.
DETAIL_MAX = 120

#: The marker ending a capped string: the cut backs up to the last
#: word boundary inside the limit, so a capped detail never ends
#: mid-word without saying it was cut.
ELLIPSIS = "..."

#: At most this many characters in the reply title.
TITLE_MAX = 200

#: At most this many events after repeats are folded.
MAX_EVENTS = 40

#: Seconds a cached head-SHA check rollup is served without a new
#: forge read: the read cache's PR-state TTL, which exists because
#: ships poll it while waiting for checks, so one rule paces both.
CHECKS_TTL_S = readcache.PR_STATE_TTL_S

#: At most this many tickets keep a cached created time: the stamp is
#: immutable, so entries never refresh, and the bound caps memory on
#: a host that serves many tickets.
CREATED_CACHE_MAX = 1000

#: Journal skip codes that read as waiting for the ticket: the drive
#: gate's vocabulary. ``load`` and ``cap`` reuse their one owners
#: (the admission gate and the drive day-cap code); the rest are the
#: gate's own literals, named here with the gate as their source.
#: ``waiting`` is the refused-resume backoff's skip code: a ticket
#: waiting out its retry wait instead of a fresh refusal.
WAIT_CODES = (
    "blocked",
    "hold",
    "branch-green",
    admission.LOAD,
    drivestate.DAY_CAP_CODE,
    "area",
    "waiting",
)

#: Journal event names as the timeline shows them. Skip and waiting
#: rows are both waits for the ticket; anything unlisted keeps its
#: own event name, so a new pass event never vanishes.
EVENT_KINDS = {
    "skip": "wait",
    "waiting": "wait",
    "start": "start",
    "release": "release",
    "restart": "restart",
    "worker-resume": "resume",
    "give_up": "give-up",
}

#: Release causes the drive journals, one per release site: research
#: hands the ticket back, orphan, stuck and worker-failed free a held
#: claim, reviewed releases after handoff, takeover after a refused
#: reprompt. Anything outside this vocabulary reads as absent, so a
#: future free-text cause (a path, a holder, a reason sentence) never
#: reaches the wire.
RELEASE_CAUSES = (
    "research",
    "orphan",
    "reviewed",
    "stuck",
    "takeover",
    "worker-failed",
)

#: Worker-resume outcomes the drive journals: the failed-run
#: vocabulary (`drive.WORKER_FAILURE_OUTCOMES`), the only outcomes a
#: resume event carries. Anything else reads as absent.
RESUME_OUTCOMES = ("failed", "timed-out")

#: Start kinds the drive journals: the admission fresh kinds plus the
#: resume, fix and review proceedings (`drive.SUMMARY_KINDS`).
#: Anything else reads as a plain start.
START_KINDS = admission.FRESH_KINDS + ("resume", "fix", "review")

#: The pulls-listing budget for one timeline read: the drive pass's
#: own cap vocabulary would pull ``drive`` (and its socket seam) into
#: the serve closure, so the timeline caps its single fallback
#: listing here. The common case spends nothing: the board's stored
#: pull rows already name the open pull.
PULLS_MAX_CALLS = 5

#: A tracker answer is a miss when the provider names it missing.
_NOT_FOUND_RE = re.compile(r"\(HTTP 404\)", re.IGNORECASE)


def resolve_repo(repo):
    """The ``(project, short repo, tracker repo)`` owning repo ``repo``.

    The one repo-map rule behind ``GET /v1/timeline``, ``/v1/tail``
    and ``/v1/peek``: `resolve_route_repo` reads every route's
    ``?repo=`` spelling through here, so the three can never disagree
    on which project owns a ticket. The owner lookup runs through
    `repomaps.production_repo_maps`, the one tracker-map resolver
    the snapshot's title join reads, so the routes and the snapshot
    can never attribute a ticket to different projects. Both
    spellings resolve: a short entry name takes its own project's
    tracker repo, and a tracker repo takes the short entry feeding
    it, so a caller holding the snapshot's tracker-spelled row
    still reaches the ticket. Zero claimants (an unknown name) and
    more than one short claimant for different tracker repos both
    raise ``RepoUnknown``, the `project_tracker_key` fail-closed
    rule: an ambiguous short never validates against the first
    claimant's checkout. Short claimants that agree on one tracker
    repo resolve to the first project by name, like the tickets
    section, as does a tracker repo shared across projects. A
    registry or map the lookup cannot read propagates, so a broken
    configuration answers the route's 500 instead of a silent 404.
    """
    registered = projects.load_all()
    maps = repomaps.production_repo_maps(registered)
    short_hits = []
    for project in registered or ():
        shorts = maps.get(project.name) or {}
        if repo in shorts:
            short_hits.append((project, shorts[repo]))
    if len(short_hits) == 1:
        project, tracker_repo = short_hits[0]
        return project, repo, tracker_repo
    if len(short_hits) > 1:
        trackers = {tracker_repo for _, tracker_repo in short_hits}
        if len(trackers) == 1:
            ordered = sorted(short_hits, key=lambda hit: hit[0].name)
            return ordered[0][0], repo, ordered[0][1]
        raise RepoUnknown(f"unknown timeline repo {repo!r}")
    tracker_hits = []
    for project in registered or ():
        shorts = maps.get(project.name) or {}
        for short, tracker_repo in shorts.items():
            if tracker_repo == repo:
                tracker_hits.append((project, short, tracker_repo))
    if len(tracker_hits) == 1:
        return tracker_hits[0]
    if len(tracker_hits) > 1:
        ordered = sorted(tracker_hits, key=lambda hit: (hit[0].name, hit[1]))
        return ordered[0]
    raise RepoUnknown(f"unknown timeline repo {repo!r}")


class RepoUnknown(Exception):
    """The timeline repo names no known target (the route answers 404)."""


class TicketUnknown(Exception):
    """No source knows the ticket (the route answers 404)."""


def _epoch(value):
    """Epoch seconds for a journal or record stamp, else None. Pure.

    Numbers pass through (bools never read as times); strings parse
    through the queue's resolved-stamp rule, so journal ISO stamps
    and record epochs agree; anything else reads as unknown, never
    a guess and never an exception. A stamp with no UTC day (`nan`,
    `inf`, a value past the calendar) is unknown too, so every time
    that leaves here is finite and `_utc_day` can always date it.
    """
    if isinstance(value, str):
        value = coordevents.resolved_at_epoch(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        epoch = float(value)
        _utc_day(epoch)
    except (OverflowError, OSError, ValueError):
        return None
    return epoch


def _clean(text, limit=DETAIL_MAX):
    """External text for the wire: cleaned, one line, capped. Pure.

    Every timeline string goes through the shared external-text
    cleaner, so control and override bytes never reach the dashboard;
    newlines fold to spaces and the result caps at ``limit`` so one
    hostile journal reason cannot blow the size bound. A capped
    result backs up to the last word boundary inside the limit and
    ends with the ellipsis, so it never ends mid-word without saying
    it was cut.
    """
    cleaned = needsyou.clean_text(text)
    single = " ".join(cleaned.split())
    if len(single) <= limit:
        return single
    head = single[: limit - len(ELLIPSIS)]
    space = head.rfind(" ")
    if space > 0:
        head = head[:space]
    return head + ELLIPSIS


def _findings_text(count):
    """``"0 findings"``, ``"1 finding"``, ``"2 findings"``. Pure."""
    return f"{count} finding" if count == 1 else f"{count} findings"


def _display_names(agents, records):
    """``{agent id: "worker N" | "reviewer rN"}`` for the ticket. Pure.

    Workers number by start order, reviewers by start order, then any
    reviewer the records name but the registry lost (retention deletes
    finished entries) takes the next free number. The mapping is the
    one privacy rule: raw ids never reach a step or an event, only
    these display names. An id with no entry and no record stays
    unmapped, and the call site falls back to holder-free words
    instead of numbering a stranger.
    """
    table = {}
    ordered = sorted(
        [entry for entry in agents or () if isinstance(entry, dict)],
        key=lambda entry: (
            _epoch(entry.get("started_at")) is None,
            _epoch(entry.get("started_at")) or 0.0,
        ),
    )
    worker_names = [entry for entry in ordered if entry.get("role") == "worker"]
    for position, entry in enumerate(worker_names, 1):
        agent = entry.get("agent")
        if agent and agent not in table:
            table[agent] = f"worker {position}"
    reviewer_names = [entry for entry in ordered if entry.get("role") == reviewrecord.REVIEWER_ROLE]
    for position, entry in enumerate(reviewer_names, 1):
        agent = entry.get("agent")
        if agent and agent not in table:
            table[agent] = f"reviewer r{position}"
    position = len(reviewer_names) + 1
    for record in records or ():
        if not isinstance(record, dict):
            continue
        reviewer = record.get("reviewer")
        if reviewer and reviewer not in table:
            table[reviewer] = f"reviewer r{position}"
            position += 1
    return table


def _named(table, agent, fallback):
    """The display name for ``agent``, or ``fallback``. Pure."""
    if agent and agent in table:
        return table[agent]
    return fallback


def _rounds(records, threshold):
    """``(rounds, fix_rounds)``: every record is a review round. Pure.

    A round wants fixes when ``reviewrecord.fix_wanted`` says so at
    the ticket's threshold; a block always does, an approval only
    when a finding meets the threshold. Corrupt rows (non-dicts)
    never count as rounds.
    """
    rounds = [record for record in records or () if isinstance(record, dict)]
    wanted = [record for record in rounds if reviewrecord.fix_wanted(record, threshold)]
    return rounds, wanted


def _step(key, state, detail="", at=None, approx=False, until=None, count=None):
    """One step row: absent times stay absent. Pure."""
    row = {"key": key, "state": state}
    if at is not None:
        row["at"] = at
    if approx:
        row["approx"] = True
    if until is not None:
        row["until"] = until
    row["detail"] = detail
    if count is not None:
        row["count"] = count
    return row


def _known(value, allowed):
    """The journal token when it names a known token, else ``""``. Pure.

    Structured journal fields are the drive's small enumerated
    vocabulary, so anything outside the allowlist reads as absent: a
    future free-text value (a path, a holder, a reason sentence)
    never reaches an event or a step.
    """
    if isinstance(value, str) and value.strip() in allowed:
        return value.strip()
    return ""


def _event_text(entry, table):
    """Display text for one journal entry: never raw prose. Pure.

    Skip and waiting rows read as their wait code, start rows as
    ``started``: the drive's own reason sentences name unit names,
    paths and holders ("started <unit>", launch errors, stuck notes),
    so echoing them would leak all three to the wire. Release,
    restart, resume and give-up rows are rebuilt from their structured
    fields (cause, outcome) so the holder id the event names never
    reaches the wire. Codes, kinds, causes and outcomes render only
    when they name a known token (`WAIT_CODES`, `START_KINDS`,
    `RELEASE_CAUSES`, `RESUME_OUTCOMES`); anything else reads as the
    bare shape, so a future free-text value never reaches the wire.
    Anything unlisted reads as its event name, so a new pass event
    never vanishes, but its payload never does.
    """
    event = entry.get("event")
    if event in ("skip", "waiting"):
        code = _known(entry.get("code"), WAIT_CODES)
        return _clean(f"wait: {code}") if code else "wait"
    if event == "start":
        kind = _known(entry.get("kind"), START_KINDS)
        if kind and kind != "start":
            return _clean(f"started ({kind})")
        return "started"
    if event == "release":
        cause = _known(entry.get("cause"), RELEASE_CAUSES)
        return _clean(f"claim released ({cause})") if cause else "claim released"
    if event == "restart":
        return "worker restarted"
    if event == "worker-resume":
        outcome = _known(entry.get("outcome"), RESUME_OUTCOMES)
        return _clean(f"worker resumed after {outcome}") if outcome else "worker resumed"
    if event == "give_up":
        return "gave up, claim released"
    return _clean(str(event or "event"))


def _fold_journal(journal, table):
    """Journal entries as folded ``(at, first_at, kind, text, count)`` rows. Pure.

    Entries without a usable time drop out: an event the timeline
    cannot place is not shown. Repeats of one (kind, allowlisted
    code, text) fold into one row with the last time as ``at``, the
    first as ``first_at``, and the repeat ``count``. The code folds
    allowlisted, never raw: distinct hostile codes read the same
    ``"wait"`` text, so they fold instead of pushing real rows past
    ``MAX_EVENTS``.
    """
    folded = {}
    order = []
    for entry in journal or ():
        if not isinstance(entry, dict):
            continue
        at = _epoch(entry.get("at"))
        if at is None:
            continue
        event = entry.get("event")
        kind = EVENT_KINDS.get(event, event if isinstance(event, str) and event else "event")
        key = (_known(entry.get("code"), WAIT_CODES), kind, _event_text(entry, table))
        if key in folded:
            row = folded[key]
            row["count"] = int(row["count"]) + 1
            row["at"] = at
        else:
            folded[key] = {"at": at, "first_at": at, "kind": kind, "text": key[2], "count": 1}
            order.append(key)
    return [folded[key] for key in order]


def _review_rows(rounds, table):
    """One event row per review record, oldest first. Pure.

    Each row carries the record's verdict, time, reviewer display
    name and finding count; unlike journal repeats these never fold,
    so every round keeps its own row.
    """
    rows = []
    for record in rounds:
        at = _epoch(record.get("at"))
        verdict = record.get("verdict")
        verdict = verdict if isinstance(verdict, str) and verdict else "unknown"
        reviewer = record.get("reviewer")
        who = table.get(reviewer) if reviewer else None
        findings = record.get("findings")
        total = len(findings) if isinstance(findings, list) else 0
        rows.append(
            {
                "at": at,
                "first_at": at,
                "kind": "review",
                "text": _clean(
                    f"{verdict} by {who or 'unknown reviewer'}, {_findings_text(total)}"
                ),
                "count": 1,
            }
        )
    return rows


def _events(journal, rounds, table):
    """The folded event list, oldest first, at most ``MAX_EVENTS``. Pure.

    Journal repeats fold, review rows join them, timeless review rows
    sort last (never hiding a dated row), and the newest rows win the
    cap; ``truncated`` says rows were dropped.
    """
    rows = _fold_journal(journal, table) + _review_rows(rounds, table)
    rows.sort(
        key=lambda row: (
            row["at"] is None,
            row["at"] or 0.0,
            row["first_at"] is None,
            row["first_at"] or 0.0,
            row["kind"],
            row["text"],
        )
    )
    if len(rows) > MAX_EVENTS:
        return rows[len(rows) - MAX_EVENTS :], True
    return rows, False


def _waits(journal):
    """``[(at, code)]`` waits for the ticket, oldest first. Pure.

    Skip rows with one of the ``WAIT_CODES`` plus waiting rows (a
    stuck restart is a wait with no code); rows without a usable time
    drop out, like the events. Codes read through the same allowlist
    as the events, so a free-text code never reaches a step detail.
    """
    waits = []
    for entry in journal or ():
        if not isinstance(entry, dict):
            continue
        at = _epoch(entry.get("at"))
        if at is None:
            continue
        event = entry.get("event")
        code = _known(entry.get("code"), WAIT_CODES)
        if event == "skip" and code:
            waits.append((at, code))
        elif event == "waiting":
            waits.append((at, code))
    waits.sort()
    return waits


def _times(journal, event):
    """Usable times of one journal event, oldest first. Pure."""
    times = []
    for entry in journal or ():
        if not isinstance(entry, dict) or entry.get("event") != event:
            continue
        at = _epoch(entry.get("at"))
        if at is not None:
            times.append(at)
    return sorted(times)


def _until(start, end):
    """``end`` when it closes a step that started at ``start``. Pure.

    A step never ends before it starts: an end before the start (a
    re-claim after the worker started, a record older than the pull)
    reads as absent, never as a backwards step.
    """
    if start is None or end is None or end < start:
        return None
    return end


def _started_work(start, take_events, releases, work_times):
    """Whether journal start ``start`` led to work. Pure.

    A start released with no worker start and no pull open in between
    never started work: the ticket was still waiting through it, so a
    later re-take after the released claim keeps the wait's first
    productive end. A start that was never released, or had work
    before its release, ended the wait. A release lands on the claim
    it closed: one stamped exactly at the next take closes the old
    claim, never the take stamped with it, since the drive releases
    before it re-takes.
    """
    later = [moment for moment in take_events if moment > start]
    horizon = min(later) if later else float("inf")
    earlier = [moment for moment in take_events if moment < start]
    bare = [
        moment
        for moment in releases
        if start <= moment <= horizon and not (moment == start and earlier)
    ]
    if not bare:
        return True
    end = min(bare)
    return any(start <= moment <= end for moment in work_times)


def _utc_day(epoch):
    """The UTC ISO day (``YYYY-MM-DD``) of epoch seconds. Pure."""
    return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc).date().isoformat()


def _stamp_dates(rows):
    """Carry ``date`` on day-crossing rows, in place. Pure.

    When every dated row shares one UTC day, times alone are
    unambiguous and no row carries a date. When the days turn over,
    the first dated row and every row whose UTC day differs from the
    previous dated row's carry their UTC ISO day beside ``at``, so a
    view rendering times alone can still show the date where the days
    turn over. Timeless rows keep no date and never break the chain.
    """
    days = set()
    for row in rows:
        at = _epoch(row.get("at"))
        if at is None:
            continue
        days.add(_utc_day(at))
    if len(days) < 2:
        return rows
    previous = None
    for row in rows:
        at = _epoch(row.get("at"))
        if at is None:
            continue
        day = _utc_day(at)
        if previous is None or day != previous:
            row["date"] = day
        previous = day
    return rows


def _rounds_text(total, wanted):
    """``"2 review rounds, 1 wanted fixes"``. Pure."""
    rounds = f"{total} review round" if total == 1 else f"{total} review rounds"
    fixes = "1 wanted fix" if wanted == 1 else f"{wanted} wanted fixes"
    return f"{rounds}, {fixes}"


def _record_text(record, table):
    """``"block by reviewer r1, 2 findings"`` for one record. Pure."""
    verdict = record.get("verdict")
    verdict = verdict if isinstance(verdict, str) and verdict else "unknown"
    reviewer = record.get("reviewer")
    who = table.get(reviewer) if reviewer else None
    findings = record.get("findings")
    total = len(findings) if isinstance(findings, list) else 0
    return f"{verdict} by {who or 'unknown reviewer'}, {_findings_text(total)}"


def build_timeline(bundle, now):
    """The timeline document for one ticket's bundle. Pure.

    ``bundle`` carries the ticket (repo, tracker repo, number, title,
    state, created and updated times, close reason), the board claim
    time and holder, the ticket's drive-journal entries, its registry
    entries, its review records, the linked pull (or ``{}`` for none,
    ``None`` when unread), the check rollup (or ``None``), the resume
    budget and backoff, the fix-round threshold, whether the title
    requires a UI review, and ``partial`` (true while the forge-fed
    parts are still filling in the background). ``now`` is epoch
    seconds. A malformed bundle raises ``ValueError``; every
    source-shaped gap reads as ``unknown``, never invented.
    """
    if not isinstance(bundle, dict):
        raise ValueError("timeline bundle must be a dict")
    ticket = bundle.get("ticket")
    if not isinstance(ticket, dict):
        raise ValueError("timeline bundle needs a ticket")
    number = ticket.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError(f"timeline ticket number {number!r} must be a positive integer")
    repo = ticket.get("repo") or ""
    threshold = bundle.get("fix_threshold") or reviewrecord.DEFAULT_FIX_THRESHOLD
    try:
        threshold = reviewrecord.check_threshold(threshold)
    except ValueError:
        raise ValueError(f"timeline fix threshold {threshold!r} is unknown") from None

    closed = ticket.get("state") == "closed"
    journal = bundle.get("journal") or []
    agents = bundle.get("agents") or []
    records = bundle.get("records") or []
    table = _display_names(agents, records)
    rounds, wanted = _rounds(records, threshold)

    waits = _waits(journal)
    starts = _times(journal, "start")
    releases = _times(journal, "release")
    claim_at = _epoch(bundle.get("claim_at"))
    taken_at = None
    ready_until = None
    ready_at = None

    ordered = sorted(
        [entry for entry in agents if isinstance(entry, dict)],
        key=lambda entry: (
            _epoch(entry.get("started_at")) is None,
            _epoch(entry.get("started_at")) or 0.0,
        ),
    )
    workers = [entry for entry in ordered if entry.get("role") == "worker"]
    worker_starts = []
    for entry in workers:
        at = _epoch(entry.get("started_at"))
        if at is not None:
            worker_starts.append(at)
    worker_start = max(worker_starts) if worker_starts else None
    latest = workers[-1] if workers else None
    # Like the registry: any end stamp means ended, even one with no usable time.
    running = latest is not None and latest.get("ended_at") is None
    latest_end = _epoch(latest.get("ended_at")) if latest is not None else None
    latest_outcome = latest.get("outcome") if latest is not None else None

    resumes = [
        entry
        for entry in journal
        if isinstance(entry, dict) and entry.get("event") == "worker-resume"
    ]
    resume_holder = None
    resume_at = None
    for entry in resumes:
        at = _epoch(entry.get("at"))
        if at is None:
            continue
        if resume_at is None or at >= resume_at:
            resume_at = at
            resume_holder = entry.get("agent")
    resume_count = sum(1 for entry in resumes if entry.get("agent") == resume_holder)
    resume_max = bundle.get("resume_max")
    if isinstance(resume_max, bool) or not isinstance(resume_max, int):
        resume_max = None
    backoff = bundle.get("resume_backoff_s")
    if isinstance(backoff, bool) or not isinstance(backoff, (int, float)):
        backoff = None
    next_try = None
    if (
        latest is not None
        and not running
        and latest_outcome is not None
        and latest_outcome != "ok"
        and latest_end is not None
        and backoff is not None
        and (resume_max is None or resume_count < resume_max)
        and now < latest_end + backoff
    ):
        next_try = latest_end + backoff
    resume_bit = ""
    if resume_count > 0:
        resume_bit = f", resumed {resume_count}"
        if resume_max is not None:
            resume_bit += f" of {resume_max}"
    if next_try is not None:
        resume_bit += f", next try in {max(0, int(next_try - now))}s"

    pull = bundle.get("pull")
    pull_known = pull is not None
    pull_open = isinstance(pull, dict) and bool(pull) and pull.get("state") == "open"
    pull_merged = isinstance(pull, dict) and bool(pull) and pull.get("state") == "merged"
    pull_number = pull.get("number") if isinstance(pull, dict) else None
    checks = bundle.get("checks")
    checks_state = checks.get("state") if isinstance(checks, dict) else None
    pending = checks.get("pending") if isinstance(checks, dict) else None
    if isinstance(pending, bool) or not isinstance(pending, int):
        pending = None

    latest_record = rounds[-1] if rounds else None
    latest_wants_fix = latest_record is not None and reviewrecord.fix_wanted(
        latest_record, threshold
    )
    first_record_at = _epoch(rounds[0].get("at")) if rounds else None
    latest_record_at = _epoch(latest_record.get("at")) if latest_record is not None else None
    approving = latest_record is not None and reviewrecord.approves(latest_record)

    pull_opened = _epoch(pull.get("opened_at")) if isinstance(pull, dict) else None
    pull_merged_at = _epoch(pull.get("merged_at")) if isinstance(pull, dict) else None
    updated_at = _epoch(ticket.get("updated_at"))
    created_at = _epoch(ticket.get("created_at"))
    first_wait_code = waits[0][1] if waits else ""
    last_wait_code = waits[-1][1] if waits else ""

    take_events = sorted(starts + ([claim_at] if claim_at is not None else []))
    work_times = sorted(worker_starts + ([pull_opened] if pull_opened is not None else []))
    take_side = [claim_at] if claim_at is not None else []
    take_side += [
        start for start in starts if _started_work(start, take_events, releases, work_times)
    ]
    if take_side:
        taken_at = max(take_side)
    else:
        fallback = list(worker_starts)
        if pull_opened is not None:
            fallback.append(pull_opened)
        taken_at = max(fallback) if fallback else None
    productive = list(take_side) + list(worker_starts)
    ready_until = min(productive) if productive else None
    if pull_opened is not None and (ready_until is None or pull_opened < ready_until):
        ready_until = pull_opened
    if waits and ready_until is not None:
        ready_at = min(waits[0][0], ready_until)
    elif waits:
        ready_at = waits[0][0]
    elif ready_until is not None:
        ready_at = ready_until

    steps = []
    state_word = "closed" if closed else "open"
    if created_at is not None:
        steps.append(
            _step(
                "filed",
                "done",
                state_word,
                at=created_at,
                until=_until(created_at, ready_at),
            )
        )
    else:
        steps.append(_step("filed", "unknown"))

    if taken_at is not None:
        if waits:
            detail = f"first wait: {first_wait_code}" if first_wait_code else "waited"
        else:
            detail = "no wait"
        steps.append(_step("ready", "done", detail, at=ready_at, approx=True, until=ready_until))
    elif waits:
        detail = f"waiting: {last_wait_code}" if last_wait_code else "waiting"
        steps.append(_step("ready", "waiting", detail, at=ready_at, approx=True))
    elif not closed:
        steps.append(_step("ready", "waiting", "not seen yet"))
    else:
        steps.append(_step("ready", "skipped"))

    if taken_at is not None:
        holder = _named(table, bundle.get("claim_agent"), None)
        detail = f"claimed by {holder}" if holder else "claimed"
        if claim_at is None and releases:
            detail += ", released"
        steps.append(
            _step("taken", "done", detail, at=taken_at, until=_until(taken_at, worker_start))
        )
    elif not closed:
        steps.append(_step("taken", "waiting", "not claimed yet"))
    else:
        steps.append(_step("taken", "skipped"))

    if latest is not None:
        display = _named(table, latest.get("agent"), "worker")
        started_at = _epoch(latest.get("started_at"))
        if running:
            steps.append(_step("worker", "now", f"{display} running{resume_bit}", at=started_at))
        elif latest_outcome is None:
            steps.append(
                _step(
                    "worker",
                    "unknown",
                    f"{display} ended (outcome not recorded)",
                    at=latest_end or started_at,
                    until=latest_end,
                )
            )
        elif latest_outcome == "ok":
            steps.append(
                _step(
                    "worker",
                    "done",
                    f"{display} finished (ok){resume_bit}",
                    at=started_at,
                    until=latest_end,
                )
            )
        else:
            steps.append(
                _step(
                    "worker",
                    "failed",
                    f"{display} failed ({latest_outcome}){resume_bit}",
                    at=started_at,
                    until=latest_end,
                )
            )
    elif taken_at is not None:
        steps.append(_step("worker", "unknown", "no worker recorded"))
    elif not closed:
        steps.append(_step("worker", "waiting", "no worker yet"))
    else:
        steps.append(_step("worker", "skipped"))

    if pull_open or pull_merged:
        detail = f"pull {pull_number} {pull.get('state')}"
        steps.append(
            _step(
                "pull",
                "done",
                detail,
                at=pull_opened,
                until=_until(pull_opened, first_record_at or pull_merged_at),
            )
        )
    elif not pull_known:
        steps.append(_step("pull", "unknown"))
    elif not closed:
        steps.append(_step("pull", "waiting", "no pull yet"))
    else:
        steps.append(_step("pull", "skipped", "no pull"))

    if latest_record is not None:
        detail = _record_text(latest_record, table)
        if latest_wants_fix:
            steps.append(_step("review", "now", detail, at=first_record_at))
        else:
            steps.append(
                _step("review", "done", detail, at=first_record_at, until=latest_record_at)
            )
    elif pull_open:
        steps.append(_step("review", "waiting", "waiting for review"))
    elif pull_known and closed and not pull_merged:
        steps.append(_step("review", "skipped", "no review"))
    else:
        steps.append(_step("review", "unknown"))

    if rounds:
        detail = _rounds_text(len(rounds), len(wanted))
        if latest_wants_fix:
            steps.append(
                _step(
                    "fixes",
                    "now",
                    detail,
                    at=_first_wanted_at(rounds, wanted),
                    count=len(rounds),
                )
            )
        else:
            steps.append(
                _step(
                    "fixes",
                    "done",
                    detail,
                    at=_first_wanted_at(rounds, wanted),
                    until=latest_record_at,
                    count=len(rounds),
                )
            )
        for position, record in enumerate(rounds, 1):
            at = _epoch(record.get("at"))
            sub = "done" if reviewrecord.approves(record) else "failed"
            steps.append(
                _step(
                    "fixes",
                    sub,
                    f"round {position} of {len(rounds)}: {_record_text(record, table)}",
                    at=at,
                )
            )
    elif pull_open:
        steps.append(_step("fixes", "waiting", "no review rounds yet"))
    elif pull_known and closed and not pull_merged:
        steps.append(_step("fixes", "skipped", "no fix rounds"))
    else:
        steps.append(_step("fixes", "unknown"))

    if bundle.get("ui_required"):
        steps.append(_step("ui_review", "unknown", "required, no record kind yet"))
    else:
        steps.append(_step("ui_review", "na", "not required"))

    if checks_state == "passing":
        steps.append(_step("checks", "done", "passing"))
    elif checks_state == "pending" and not (pull_merged or closed):
        detail = f"{pending} pending" if pending is not None else "pending"
        steps.append(_step("checks", "now", detail, at=now, approx=True))
    elif checks_state == "pending":
        # The pull already landed (or the ticket closed): no more check
        # runs are coming, so a stale pending rollup reads as done at
        # the merge time, or unknown when the merge time is missing,
        # never as now at the request time.
        detail = f"{pending} pending" if pending is not None else "pending"
        if pull_merged_at is not None:
            steps.append(_step("checks", "done", detail, at=pull_merged_at))
        else:
            steps.append(_step("checks", "unknown", detail))
    elif checks_state == "failing":
        steps.append(_step("checks", "failed", "failing"))
    elif pull_open:
        steps.append(_step("checks", "waiting", "not read yet"))
    elif pull_merged or not pull_known:
        steps.append(_step("checks", "unknown"))
    elif not closed:
        steps.append(_step("checks", "waiting", "no pull yet"))
    else:
        steps.append(_step("checks", "skipped", "no checks"))

    if latest_record is not None:
        reviewer = latest_record.get("reviewer")
        who = table.get(reviewer) if reviewer else None
        who = who or "unknown reviewer"
        if approving and not latest_wants_fix:
            steps.append(
                _step(
                    "approved",
                    "done",
                    f"approved by {who}",
                    at=latest_record_at,
                    until=_until(latest_record_at, pull_merged_at),
                )
            )
        else:
            steps.append(_step("approved", "now", f"changes wanted by {who}", at=latest_record_at))
    elif pull_open:
        steps.append(_step("approved", "waiting", "not approved yet"))
    elif pull_known and closed and not pull_merged:
        steps.append(_step("approved", "skipped", "not approved"))
    else:
        steps.append(_step("approved", "unknown"))

    if pull_merged:
        steps.append(
            _step(
                "merged",
                "done",
                "merged",
                at=pull_merged_at,
                until=_until(pull_merged_at, updated_at),
            )
        )
    elif not pull_known:
        steps.append(_step("merged", "unknown"))
    elif not closed:
        steps.append(_step("merged", "waiting", "not merged yet"))
    else:
        steps.append(_step("merged", "skipped", "not merged"))

    if closed:
        reason = ticket.get("closed_reason")
        detail = reason if isinstance(reason, str) and reason.strip() else state_word
        steps.append(_step("closed", "done", _clean(detail), at=updated_at, approx=True))
    else:
        steps.append(_step("closed", "waiting", "open"))

    if not closed:
        for row in steps:
            if row["state"] == "waiting":
                row["state"] = "next"
                break

    events, truncated = _events(journal, rounds, table)
    _stamp_dates(steps)
    _stamp_dates(events)
    return {
        "schema": TIMELINE_SCHEMA,
        "ref": f"{repo}#{number}",
        "title": _clean(ticket.get("title") or "", TITLE_MAX),
        "as_of": now,
        "steps": steps,
        "events": events,
        "truncated": truncated,
        "partial": bool(bundle.get("partial", False)),
    }


def _first_wanted_at(rounds, wanted):
    """The first fix-wanting round's time, else the first round's. Pure."""
    for record in rounds:
        if record in wanted:
            at = _epoch(record.get("at"))
            if at is not None:
                return at
    for record in rounds:
        at = _epoch(record.get("at"))
        if at is not None:
            return at
    return None


def resolve_route_repo(repo):
    """``(root, short repo, tracker repo)`` for a route ``?repo=``.

    The one spelling rule behind the timeline, tail and peek routes:
    registered spellings (the short entry name or the snapshot's
    tracker spelling) resolve through `resolve_repo`, the one repo-map
    rule, then validate in the owning root, so a known repo with a
    broken clone propagates for the route's 500 instead of reading as
    the next project's miss. A spelling no project owns falls back to
    the checkout at the working directory, the tail route's rule, so a
    checkout-relative spelling reaches the same document there and
    here; when that checkout is missing or broken the spelling reads
    as unknown. The tracker spelling is the wanted spelling there, so
    journal and board keys still match for projects whose tracker
    spelling is the entry name.
    """
    try:
        owner, short_repo, tracker_repo = resolve_repo(repo)
    except RepoUnknown:
        try:
            root = settings.find_root(os.getcwd())
        except Exception:
            raise RepoUnknown(f"unknown timeline repo {repo!r}") from None
        if root is None:
            raise RepoUnknown(f"unknown timeline repo {repo!r}") from None
        try:
            launch.target(root, repo)
        except Exception:
            raise RepoUnknown(f"unknown timeline repo {repo!r}") from None
        return root, repo, repo
    launch.target(owner.root, short_repo)
    return owner.root, short_repo, tracker_repo


def _read_jsonl_rows(path):
    """Dict rows from one JSONL file, oldest first; unreadable reads as empty."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        row = coord._parse_entry(line)
        if isinstance(row, dict):
            rows.append(row)
    return rows


def production_store(tracker_repo, number):
    """The board's issue row, linked pulls and claim for one ticket.

    `{"issue": {"title", "state", "updated_at"} | None, "pulls":
    [{"number", "state", "updated_at"}], "claim": {"agent",
    "claimed_at"} | None}`. The updated time prefers the tracker's
    stamp and falls back to the sync time, the shipped list's rule.
    A missing or unreadable store reads as all-None: the tracker may
    still know the ticket.
    """
    try:
        if not os.path.exists(board.db_path()):
            return {"issue": None, "pulls": [], "claim": None}
        with board.open_store() as store:
            rows = store.poll_snapshot()
            claims = store.claims_all()
    except Exception:  # noqa: BLE001 - a broken store degrades the fields, never the route
        return {"issue": None, "pulls": [], "claim": None}
    issue = None
    for row in rows or ():
        if (
            getattr(row, "kind", "issue") == "issue"
            and getattr(row, "repo", "") == tracker_repo
            and getattr(row, "number", 0) == number
        ):
            updated = getattr(row, "tracker_updated_at", 0.0)
            if not isinstance(updated, (int, float)) or updated <= 0:
                updated = getattr(row, "fetched_at", 0.0)
            issue = {
                "title": getattr(row, "title", "") or "",
                "state": getattr(row, "state", "open") or "open",
                "updated_at": updated,
            }
            break
    pr_rows = [
        row
        for row in rows or ()
        if getattr(row, "kind", "") == "pr" and getattr(row, "repo", "") == tracker_repo
    ]
    try:
        linked = tickets.link_pulls(pr_rows).get((tracker_repo, number), [])
    except Exception:  # noqa: BLE001 - an unlinkable row reads as no pull, never fatal
        linked = []
    claim = None
    try:
        held = (claims or {}).get((tracker_repo, number))
    except Exception:  # noqa: BLE001 - claims_all already returned; a bad key never fails
        held = None
    if held is not None:
        claim = {
            "agent": getattr(held, "agent", ""),
            "claimed_at": getattr(held, "claimed_at", 0.0),
        }
    return {"issue": issue, "pulls": list(linked), "claim": claim}


def production_journal(tracker_repo, number):
    """The ticket's drive-journal entries, oldest first.

    Archives read before the live file, the journal route's rule, so
    a slow poller still sees a continuous log. The `ticket` refs the
    drive writes are tracker-spelled, so the filter uses the tracker
    repo. A missing journal reads as empty: the steps then come from
    the other sources.
    """
    try:
        live_path = drivestate.journal_path()
    except Exception:  # noqa: BLE001 - no state dir reads as no journal, never fatal
        return []
    directory = os.path.dirname(live_path)
    entries = []
    try:
        names = coord.journal_archive_names(directory)
    except Exception:  # noqa: BLE001 - an unreadable dir reads as no archives
        names = []
    for name in names:
        entries.extend(_read_jsonl_rows(os.path.join(directory, name)))
    entries.extend(_read_jsonl_rows(live_path))
    ref = f"{tracker_repo}#{number}"
    return [entry for entry in entries if entry.get("ticket") == ref]


def production_registry(short_repo, tracker_repo, number):
    """The ticket's registry entries, oldest start first.

    Registry rows name the short entry (never a tracker's reference
    syntax), while the timeline looks the ticket up by tracker repo,
    so the read unions both spellings: a running worker finds its
    step however the ticket was spelled. Each entry carries the agent
    id (for the display-name mapping), role, start, end and outcome.
    An unreadable registry reads as no entries: the worker step then
    reads unknown, never invented.
    """
    try:
        found = registry.load_all()
    except Exception:  # noqa: BLE001 - a broken registry degrades the step, never the route
        return []
    spellings = {short_repo, tracker_repo}
    entries = []
    for entry in found or ():
        if not isinstance(entry, dict):
            continue
        ticket = entry.get("ticket")
        if not isinstance(ticket, dict):
            continue
        if ticket.get("repo") not in spellings or ticket.get("number") != number:
            continue
        entries.append(
            {
                "agent": entry.get("id"),
                "role": entry.get("role"),
                "started_at": entry.get("started_at"),
                "ended_at": entry.get("ended_at"),
                "outcome": entry.get("outcome"),
            }
        )
    entries.sort(
        key=lambda entry: (
            _epoch(entry.get("started_at")) is None,
            _epoch(entry.get("started_at")) or 0.0,
        )
    )
    return entries


def production_records(short_repo, number):
    """The ticket's valid review records, oldest first.

    Each record carries its verdict, time, reviewer, author and
    finding severities: everything the review, fixes and approved
    steps plus the per-round rows and the reviewer display names
    need. The author rides along because the verdict gates
    (`approves`, `fix_wanted`) refuse a record that names no author:
    without it every round would read as failed and wanting fixes.
    """
    try:
        found = reviewrecord.all_records(short_repo, number)
    except Exception:  # noqa: BLE001 - an unreadable reviews dir reads as no rounds
        return []
    records = []
    for record in found or ():
        if not isinstance(record, dict):
            continue
        findings = record.get("findings")
        records.append(
            {
                "verdict": record.get("verdict"),
                "at": record.get("at"),
                "reviewer": record.get("reviewer"),
                "author": record.get("author"),
                "findings": [
                    {"severity": entry.get("severity")}
                    for entry in findings
                    if isinstance(entry, dict)
                ]
                if isinstance(findings, list)
                else [],
            }
        )
    return records


def production_limits(short_repo):
    """The resume budget, backoff and fix threshold for one repo (either spelling).

    The drive's own settings keys, read from the owning project's
    root (the same owner `resolve_route_repo` validates), with the
    registry defaults when the settings cannot be read: the timeline
    never refuses for a configuration it does not need to enforce,
    and the installed service reads the owning project's settings
    outside any checkout.
    """
    try:
        owner, resolved_short, _tracker = resolve_repo(short_repo)
    except Exception:  # noqa: BLE001 - no owner reads as defaults, never fatal
        owner = None
        resolved_short = short_repo
    resolved = None
    if owner is not None:
        try:
            resolved = settings.load(root=owner.root, repo=resolved_short)
        except Exception:  # noqa: BLE001 - unreadable settings read as defaults
            resolved = None
    if isinstance(resolved, dict):
        values = resolved
    elif resolved is None:
        values = {}
    else:
        try:
            values = {
                "drive.worker_resume_max": resolved["drive.worker_resume_max"],
                "drive.worker_resume_backoff_s": resolved["drive.worker_resume_backoff_s"],
                "drive.fix_round_threshold": resolved["drive.fix_round_threshold"],
            }
        except Exception:  # noqa: BLE001 - unreadable values read as defaults
            values = {}
    registry_defaults = settings.REGISTRY
    resume_max = values.get(
        "drive.worker_resume_max", registry_defaults["drive.worker_resume_max"].default
    )
    backoff = values.get(
        "drive.worker_resume_backoff_s",
        registry_defaults["drive.worker_resume_backoff_s"].default,
    )
    threshold = values.get("drive.fix_round_threshold", reviewrecord.DEFAULT_FIX_THRESHOLD)
    try:
        threshold = reviewrecord.check_threshold(threshold)
    except ValueError:
        threshold = reviewrecord.DEFAULT_FIX_THRESHOLD
    return {"resume_max": resume_max, "resume_backoff_s": backoff, "fix_threshold": threshold}


def production_tracker_item(tracker_repo, number, *, strict=False):
    """``{"title", "state", "created_at"}`` for one ticket, or None.

    One paced tracker read: the created time never changes, so the
    assembly caches the answer itself (bounded) and later polls cost
    nothing. A miss reads as None; an outage reads as None too,
    unless ``strict`` (the board missed the ticket, so the tracker is
    the only source left), when anything but a miss propagates and
    the route answers 500 instead of a false 404.
    """
    try:
        item = trackers.production_tracker().item(tracker_repo, number)
    except Exception as exc:  # noqa: BLE001 - the strict branch decides, never the reader
        if strict and not (
            isinstance(exc, tracker_iface.TrackerError) and _NOT_FOUND_RE.search(str(exc))
        ):
            raise
        return None
    created = getattr(item, "created_at", 0.0)
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        created = 0.0
    return {
        "title": getattr(item, "title", None),
        "state": getattr(item, "state", None),
        "created_at": created or None,
    }


def production_pulls(tracker_repo, number, stored, *, strict=False):
    """``{"number", "state", "merged_at"}`` for the ticket's pull, or None.

    The board's stored pull rows name the open pull with no GitHub
    call, which covers the common case. Otherwise one capped pulls
    listing finds the open pull, or the merged one with its real
    merge time; a miss reads as None and the pull step reads unknown,
    while an outage with ``strict`` propagates like the tracker read.
    """
    found = _stored_pull(stored)
    if found is not None:
        return found
    try:
        index = trackers.production_tracker().pulls_index(
            tracker_repo, PULLS_MAX_CALLS, merged_since=0.0
        )
    except Exception as exc:  # noqa: BLE001 - the strict branch decides, never the reader
        if strict and not (
            isinstance(exc, tracker_iface.TrackerError) and _NOT_FOUND_RE.search(str(exc))
        ):
            raise
        return None
    try:
        candidates = (index.by_issue or {}).get(number, ())
        complete = bool(getattr(index, "complete", False))
    except Exception:  # noqa: BLE001 - an unusable index reads as no pull
        return None
    for item in candidates or ():
        if getattr(item, "kind", "") == "pr" and getattr(item, "state", "") == "open":
            return {"number": getattr(item, "number", 0), "state": "open", "merged_at": None}
    for item in candidates or ():
        if getattr(item, "kind", "") == "pr" and getattr(item, "state", "") == "merged":
            merged = getattr(item, "merged_at", 0.0)
            return {
                "number": getattr(item, "number", 0),
                "state": "merged",
                "merged_at": merged or None,
            }
    if complete:
        return {}
    return None


def production_forge(tracker_repo, number):
    """One pull request as plain data, or None.

    The single paced forge read the checks step costs: state, head
    SHA, opened time and the head check rollup. A miss and an outage
    both read as None; the assembly then serves the cached rollup
    when it has one.
    """
    try:
        pull = trackers.production_forge().pull_request(tracker_repo, number)
    except Exception:  # noqa: BLE001 - an outage degrades the pull, never the route
        return None
    return {
        "state": getattr(pull, "state", None),
        "head_sha": getattr(pull, "head_sha", None),
        "opened_at": getattr(pull, "opened_at", None),
        "checks_state": getattr(pull, "checks_state", None),
        "checks_pending": getattr(pull, "checks_pending", None),
    }


#: At most this many head-SHA check rollups stay cached: one entry
#: per pull with a recent timeline view, old heads dropping off the
#: front, so a fleet of long-lived pulls cannot grow the server.
CHECKS_CACHE_MAX = 256


def _valid_pull(value):
    """``value`` as a pull dict with a usable number, else None. Pure."""
    if not isinstance(value, dict) or not value:
        return None
    number = value.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return None
    state = value.get("state")
    if state not in ("open", "merged", "closed"):
        return None
    return value


def _remember_checks(checks_cache, key, sha, opened_at, state, pending, now):
    """Cache one head-SHA rollup, bounded. Pure except for the store."""
    try:
        checks_cache[key] = (sha, opened_at, state, pending, now)
        while len(checks_cache) > CHECKS_CACHE_MAX:
            checks_cache.pop(next(iter(checks_cache)))
    except Exception:  # noqa: BLE001 - a hostile cache mapping never fails the read
        pass


#: Seconds a pull-discovery answer is served without a new listing:
#: the same cadence as the check rollup, so one background refresh
#: paces both.
PULLS_TTL_S = 60

#: At most this many per-ticket pull discoveries stay cached: one
#: entry per recently viewed ticket, so a host serving many tickets
#: cannot grow the server.
PULLS_CACHE_MAX = 1000

#: Seconds an inconclusive pull discovery (an incomplete listing, a
#: failed read) is served without a new listing: short, so a ticket
#: whose index is struggling stops relisting on every poll but still
#: retries soon.
PULLS_NEGATIVE_TTL_S = 10


def _stored_pull(stored):
    """The board's stored open pull, else its stored merged one, else None. Pure.

    The one stored-pull scan behind the pulls seam: the board's
    stored rows name the open pull with no GitHub call, which covers
    the common case, and the merged one carries the ticket when the
    pull already landed.
    """
    for row in stored or ():
        if not isinstance(row, dict):
            continue
        if row.get("state") == "open":
            return {"number": row.get("number"), "state": "open", "merged_at": None}
    for row in stored or ():
        if not isinstance(row, dict):
            continue
        if row.get("state") == "merged":
            return {"number": row.get("number"), "state": "merged", "merged_at": None}
    return None


def _remember_pulls(pulls_cache, key, discovery, now):
    """Cache one ticket's pull discovery, bounded. Pure except for the store.

    The discovery is the raw read (a dict, or None when the listing
    was inconclusive): the reader applies the full TTL to a dict and
    the short negative TTL to None.
    """
    try:
        pulls_cache[key] = (discovery, now)
        while len(pulls_cache) > PULLS_CACHE_MAX:
            pulls_cache.pop(next(iter(pulls_cache)))
    except Exception:  # noqa: BLE001 - a hostile cache mapping never fails the read
        pass


def _default_resolve(repo):
    """``(short repo, tracker repo)`` for a route ``?repo=``, or ``RepoUnknown``.

    The one spelling rule behind the timeline, tail and peek routes
    through `resolve_route_repo`: either spelling resolves, with the
    tail route's checkout fallback for a spelling no project owns.
    """
    _root, short_repo, tracker_repo = resolve_route_repo(repo)
    return short_repo, tracker_repo


def assemble_bundle(
    repo,
    number,
    *,
    now,
    resolve=None,
    store=None,
    journal=None,
    registry=None,
    records=None,
    tracker=None,
    pulls=None,
    forge=None,
    limits=None,
    created_cache=None,
    checks_cache=None,
    pulls_cache=None,
    wait_for_forge=True,
):
    """The pure builder's bundle for one ticket, from live readers.

    Every source is an injectable seam defaulting to the production
    reader: ``resolve`` maps the repo spelling, ``store`` reads the
    board row, pulls and claim, ``journal`` the ticket's drive-journal
    entries, ``registry`` its agent entries (taking both repo
    spellings, short and tracker, and unioning them, since registry
    rows file under the short entry), ``records`` its review
    records, ``tracker`` the live item (created time, cached forever),
    ``pulls`` the linked pull, ``forge`` the single pull read (head
    and check rollup, cached per head SHA; a failing read serves the
    cached rollup), and ``limits`` the resume
    budget, backoff and fix threshold. ``pulls_cache`` remembers one
    ticket's pull discovery; ``wait_for_forge`` answers from the
    caches without a new network read and reports ``partial`` while a
    background refresh is still filling them, so a cold first view
    answers instantly instead of blocking on the tracker and forge
    seams. The exception is a ticket no local source knows: telling
    a tracker-only ticket from an unknown one costs one synchronous
    tracker read (the forge stays untouched), so that cold view waits
    out the tracker and still answers ``partial``. Unknown repos
    raise ``RepoUnknown`` and tickets no source knows raise
    ``TicketUnknown``; a source failure degrades its fields to
    unknown, never the whole bundle, except the board-missed ticket
    whose tracker and pulls reads fail, which propagates for the
    route's 500.
    """
    if created_cache is None:
        created_cache = {}
    if checks_cache is None:
        checks_cache = {}
    if pulls_cache is None:
        pulls_cache = {}
    skipped = set()
    short_repo, tracker_repo = (resolve or _default_resolve)(repo)
    stored = (store or production_store)(tracker_repo, number)
    if not isinstance(stored, dict):
        stored = {}
    issue = stored.get("issue")
    if not isinstance(issue, dict):
        issue = None
    strict = issue is None
    stored_pulls = stored.get("pulls")
    if pulls is None:

        def pulls(reader_repo, reader_number, reader_stored):
            return production_pulls(reader_repo, reader_number, reader_stored, strict=strict)

    pull = None
    raw_pull = None
    if wait_for_forge:
        raw_pull = pulls(tracker_repo, number, stored_pulls)
        pull = _valid_pull(raw_pull)
        if not stored_pulls:
            # An inconclusive read (an incomplete listing, a failed
            # read) caches as a short negative: the next polls answer
            # from it instead of relisting on every poll, then retry.
            _remember_pulls(pulls_cache, (tracker_repo, number), raw_pull, now)
    else:
        pull = _valid_pull(_stored_pull(stored_pulls))
        if pull is None:
            try:
                discovered = pulls_cache.get((tracker_repo, number))
            except Exception:  # noqa: BLE001 - a hostile cache mapping reads as a miss
                discovered = None
            fresh_pull = (
                isinstance(discovered, tuple)
                and len(discovered) == 2
                and isinstance(discovered[1], (int, float))
                and now - discovered[1]
                < (PULLS_TTL_S if isinstance(discovered[0], dict) else PULLS_NEGATIVE_TTL_S)
            )
            if fresh_pull:
                remembered = discovered[0]
                pull = _valid_pull(remembered)
                raw_pull = remembered if isinstance(remembered, dict) else None
            else:
                skipped.add("pulls")
                raw_pull = None
    agents = (registry or production_registry)(short_repo, tracker_repo, number)
    rounds = (records or production_records)(short_repo, number)
    entries = (journal or production_journal)(tracker_repo, number)
    local_known = any([issue, entries, agents, rounds, pull])
    tracked = None
    try:
        cached = created_cache.get((tracker_repo, number))
    except Exception:  # noqa: BLE001 - a hostile cache mapping reads as a miss
        cached = None
    if isinstance(cached, (int, float)) and not isinstance(cached, bool):
        tracked = {"title": None, "state": None, "created_at": cached or None}
    elif wait_for_forge or not local_known:
        if tracker is None:

            def tracker(reader_repo, reader_number):
                return production_tracker_item(reader_repo, reader_number, strict=strict)

        tracked = tracker(tracker_repo, number)
        if not isinstance(tracked, dict):
            tracked = None
        else:
            created = _epoch(tracked.get("created_at"))
            if created is not None:
                try:
                    if len(created_cache) >= CREATED_CACHE_MAX:
                        created_cache.pop(next(iter(created_cache)))
                    created_cache[(tracker_repo, number)] = created
                except Exception:  # noqa: BLE001 - a hostile cache mapping never fails the read
                    pass
    else:
        skipped.add("tracker")
    if not any([issue, tracked, entries, agents, rounds, pull]):
        raise TicketUnknown(f"no source knows {tracker_repo}#{number}")
    limits_fn = limits or production_limits
    try:
        budget = limits_fn(short_repo)
    except Exception:  # noqa: BLE001 - limits never fail the bundle; defaults cover
        budget = {}
    if not isinstance(budget, dict):
        budget = {}

    checks = None
    if pull is not None:
        key = (tracker_repo, pull["number"])
        entry = None
        try:
            entry = checks_cache.get(key)
        except Exception:  # noqa: BLE001 - a hostile cache mapping reads as a miss
            entry = None
        fresh = (
            isinstance(entry, tuple)
            and len(entry) == 5
            and isinstance(entry[4], (int, float))
            and now - entry[4] < CHECKS_TTL_S
        )
        forged = None
        if not fresh and wait_for_forge:
            try:
                forged = (forge or production_forge)(tracker_repo, pull["number"])
            except Exception:  # noqa: BLE001 - a failed read serves the cached rollup
                forged = None
            if not isinstance(forged, dict):
                forged = None
        elif not fresh:
            skipped.add("forge")
        if forged is not None:
            head = forged.get("head_sha")
            opened = _epoch(forged.get("opened_at"))
            state = forged.get("checks_state")
            pending = forged.get("checks_pending")
            if state in ("passing", "failing", "pending"):
                _remember_checks(checks_cache, key, head, opened, state, pending, now)
                checks = {"state": state, "pending": pending}
            live_state = forged.get("state")
            if live_state in ("open", "merged", "closed"):
                pull = dict(pull, state=live_state)
            if opened is not None:
                pull = dict(pull, opened_at=opened)
            if isinstance(head, str) and head:
                pull = dict(pull, head_sha=head)
        elif isinstance(entry, tuple) and len(entry) == 5:
            _head, opened, state, pending, _fetched = entry
            if state in ("passing", "failing", "pending"):
                checks = {"state": state, "pending": pending}
            if _epoch(opened) is not None:
                pull = dict(pull, opened_at=opened)
            if isinstance(_head, str) and _head:
                pull = dict(pull, head_sha=_head)

    title = None
    state = None
    created = None
    if tracked is not None:
        title = tracked.get("title")
        state = tracked.get("state")
        created = _epoch(tracked.get("created_at"))
    if not isinstance(title, str) or not title:
        title = issue.get("title") if issue is not None else ""
    if title is None:
        title = ""
    if state not in ("open", "closed"):
        state = issue.get("state") if issue is not None else None
    if state not in ("open", "closed"):
        state = "open"
    updated = _epoch(issue.get("updated_at")) if issue is not None else None
    claim = stored.get("claim")
    claim_at = None
    claim_agent = None
    if isinstance(claim, dict):
        claim_at = _epoch(claim.get("claimed_at")) or None
        agent = claim.get("agent")
        claim_agent = agent if isinstance(agent, str) and agent else None
    partial = bool(skipped)
    return {
        "partial": partial,
        "ticket": {
            "repo": short_repo,
            "tracker_repo": tracker_repo,
            "number": number,
            "title": title,
            "state": state,
            "created_at": created,
            "updated_at": updated,
            "closed_reason": None,
        },
        "claim_at": claim_at,
        "claim_agent": claim_agent,
        "journal": entries,
        "agents": agents,
        "records": rounds,
        "pull": pull if pull is not None else ({} if isinstance(raw_pull, dict) else None),
        "checks": checks,
        "resume_max": budget.get("resume_max"),
        "resume_backoff_s": budget.get("resume_backoff_s"),
        "fix_threshold": budget.get("fix_threshold", reviewrecord.DEFAULT_FIX_THRESHOLD),
        "ui_required": uireview.requires_ui_review(title),
    }
