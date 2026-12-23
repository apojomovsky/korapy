"""The fleet starvation watchdog: idle capacity while work waits.

The dispatch pass appends one numeric line per pass (time, startable,
started, live, the cap, the spent request allowance, the top refusal
causes); the verdict derives `starved` from those lines alone, never
by parsing journal prose. The pass announces a starved verdict through
the doctor row, the needs-you list, the dashboard band (all three read
the recorded episode) and one notification through the injected `send`
(the stdout-adapter equivalent of docs/24 section 1: production prints
to the pass's stderr, tests inject a fake). A failed pass announces
through the same path, recorded by the unit's `OnFailure=` hook
(`drive note-failure`), so a dying loop is reported even when the loop
cannot report itself.

Pure cores, thin seams: `classify_refusal`, `summarize`, `verdict`,
`update_on_pass` and `update_on_failure` are pure over plain data; file
reads and writes go through the small helpers beside them.
"""

import json
import os
import re as _re

from korapy import admission, drivestate, paths, settings


def _positive_int(raw, name):
    """One configured positive integer for the settings layer. Pure."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError(f"{name} must be a positive integer, not {raw!r}")
    return raw


settings.register(
    "starvation.passes",
    int,
    3,
    "consecutive pressuring passes before the watchdog calls the fleet "
    "starved (a pass pressures while startable work waits and the live "
    "count stays below the smaller of the cap and the waiting count)",
    check=lambda raw: _positive_int(raw, "starvation.passes"),
)

settings.register(
    "starvation.renotify",
    int,
    7200,
    "seconds between starvation notifications while one episode stays active",
    check=lambda raw: _positive_int(raw, "starvation.renotify"),
)

#: The default consecutive pressuring passes before a starved verdict.
DEFAULT_PASSES = settings.REGISTRY["starvation.passes"].default

#: The default seconds between notifications of one active episode.
DEFAULT_RENOTIFY_S = settings.REGISTRY["starvation.renotify"].default

#: The watchdog's causes, in ticket order: the tie-break reads this order.
CAUSES = (
    "day-cap",
    "requests",
    "share",
    "quota",
    "pause",
    "ceiling",
    "load",
    "no-eligible-work",
)

_TOP_CAUSES = 3

#: How many pass lines the log keeps: only the trailing window feeds the
#: verdict and the doctor reads the episode state, so older lines are
#: unread evidence. Trimming them drops nothing any reader needs.
PASS_LOG_MAX = 500

_CAUSE_WORDS = {
    "day-cap": "daily start cap",
    "requests": "spent request allowance",
    "share": "resource share",
    "quota": "provider quota",
    "pause": "pause file",
    "ceiling": "project ceiling",
    "load": "full host",
    "no-eligible-work": "no eligible work",
}

_CAUSE_FIX = {
    "day-cap": "wait for the UTC-day rollover, or set drive.max_starts_per_day = 0 for no cap",
    "requests": "raise drive.rest_max_calls, or wait for the next pass",
    "share": "raise the project's resources share, or free a slot on the project",
    "quota": "wait for the quota reset, or refresh readings with `korapy quota refresh`",
    "pause": "remove the pause file, or end the freeze with `korapy freeze end`",
    "ceiling": "raise the project's ceiling, or wait for a running agent to finish",
    "load": "wait for the host load to drop, or for a running agent to finish",
    "no-eligible-work": "run `korapy why` on a waiting ticket to see what holds it",
}

_FAILED_PASS_FIX = "run `korapy doctor`, fix the failure, then run `korapy drive` again"


class StarveError(Exception):
    """The watchdog's own input is unreadable or corrupt (exit 4 at the loop)."""


def resolve_passes(raw):
    """The effective consecutive-pass threshold: the default for None. Pure."""
    if raw is None:
        return DEFAULT_PASSES
    return _positive_int(raw, "starvation.passes")


def resolve_renotify_s(raw):
    """The effective renotify window in seconds: the default for None. Pure."""
    if raw is None:
        return DEFAULT_RENOTIFY_S
    return _positive_int(raw, "starvation.renotify")


#: The refusal kinds that name a cause, in the order `waiting_kind`
#: resolves them. Shown verbatim (`waiting for a slot (share)`).
NAMED_REFUSED_KINDS = ("share", "cap", "load", "pause", "disk")

#: The fallback kind for an unrecognized refusal shape. It names no
#: cause, so the dashboard reads the generic `waiting for a free slot`
#: for it, and the tables below leave it out.
FALLBACK_REFUSED_KIND = "slot"

#: Short refusal kinds for refused resumes and launches. Stable strings:
#: the pass records them, the waiting line renders them, and the docs
#: name them, so a rename is a user-visible change. The single home for
#: the tuple: the drive records them, the dashboard renders them, and
#: the classifiers below read them back. `disk` names a disk-pressure
#: refusal (the launch gate refuses with exit 75 like any other
#: capacity gate); it pressures as `load` like the launch disk text
#: but keeps no waiting note, so a disk wait never promises a
#: self-clearing slot.
REFUSED_KINDS = NAMED_REFUSED_KINDS + (FALLBACK_REFUSED_KIND,)

#: The parenthesized kind in a backoff-wait reason (`waiting for a
#: slot (share)`), as the drive records it, matched on lowered text.
#: Read only through `waiting_kind`.
_WAITING_KIND_RE = _re.compile(r"waiting for a slot \(([a-z]+)\)")

#: The backoff kinds a `waiting` skip names, to the watchdog cause for
#: `classify_refusal`. `disk` pressures as `load`, matching the launch
#: disk text. `slot` (an unrecognized refusal shape) is absent on
#: purpose: like an unrecognized launch refusal, it pressures as
#: `no-eligible-work` instead of inventing a capacity.
_WAITING_CAUSES = {
    "share": "share",
    "cap": "ceiling",
    "load": "load",
    "pause": "pause",
    "disk": "load",
}

#: The backoff kinds a `waiting` skip names, to the waiting note for
#: `transient_note`. `slot` and `disk` are absent on purpose: only
#: refusals that clear by themselves wait, so an unrecognized shape
#: stays ticket-level like an unrecognized launch refusal, and a disk
#: wait never promises a self-clearing slot.
_WAITING_NOTES = {
    "share": "resource share",
    "cap": "project ceiling",
    "load": "host load",
    "pause": "pause file",
}


def waiting_kind(reason) -> str | None:
    """The known backoff kind a waiting reason names, or None. Pure.

    The only parser for it: the watchdog and the dashboard both read
    the kind here, so they never disagree. A real reason names one
    kind; one naming several reads the first in `REFUSED_KINDS` order,
    wherever it stands in the text, so the fallback never hides a
    named kind.
    """
    text = reason.lower() if isinstance(reason, str) else ""
    found = set(_WAITING_KIND_RE.findall(text))
    return next((kind for kind in REFUSED_KINDS if kind in found), None)


def classify_refusal(code, reason) -> str | None:
    """The watchdog cause for one skipped row, or None when ticket-level. Pure.

    Capacity skips name their cause through their stable skip codes
    first (the drive's own codes through `drivestate`, the admission
    verdicts through `admission`). The launch path
    reports every late refusal (admission re-check, disk, the resource
    budget, a lost race, a dead manager) under its one `launch` code,
    so those subclassify on the loop's own reason vocabulary; anything
    unrecognized reads `no-eligible-work`, never a made-up capacity.
    A ticket waiting out a recorded backoff skips under the `waiting`
    code, which reads its parenthesized kind the same way. Ticket-level
    skips (a missing row, a block, a hold, an area lock, a live claim)
    are not capacity and read None.
    """
    if code == drivestate.DAY_CAP_CODE:
        return "day-cap"
    if code == drivestate.QUOTA_CODE:
        return "quota"
    if code in (admission.PROJECT_CEILING, admission.REPO_CAP):
        return "ceiling"
    if code in (admission.TOTAL_FULL, admission.RESERVE, admission.LOAD):
        return "load"
    if code == "launch":
        text = reason if isinstance(reason, str) else ""
        low = text.lower()
        if "race lost" in low:
            return None
        if "host saturated" in low or "disk critically low" in low:
            return "load"
        if "host full" in low:
            return "load"
        if "above" in low and "available" in low:
            return "load"
        if "quota" in low:
            return "quota"
        if "ceiling" in low:
            return "ceiling"
        if "over its" in low and "share" in low:
            return "share"
        return "no-eligible-work"
    if code == "waiting":
        return _WAITING_CAUSES.get(waiting_kind(reason), "no-eligible-work")
    return None


#: Skip codes whose refusal clears by itself: capacity the next pass
#: retries with no human touch. Anything else a pass skips on (a hold,
#: a block, an area lock, a live claim) is ticket state, not a wait.
TRANSIENT_CODES = frozenset(
    {
        drivestate.DAY_CAP_CODE,
        drivestate.QUOTA_CODE,
        admission.PROJECT_CEILING,
        admission.REPO_CAP,
        admission.TOTAL_FULL,
        admission.RESERVE,
        admission.LOAD,
    }
)

#: The waiting note per transient code.
TRANSIENT_NOTES = {
    drivestate.DAY_CAP_CODE: "daily start cap",
    drivestate.QUOTA_CODE: "provider quota",
    admission.PROJECT_CEILING: "project ceiling",
    admission.REPO_CAP: "repo cap",
    admission.TOTAL_FULL: "host full",
    admission.RESERVE: "host reserve",
    admission.LOAD: "host load",
}

#: (needle, note) pairs for transient launch-refusal text, in match
#: order: the late admission, resource, quota and pacer refusals that
#: clear by themselves. One place for the wording, so the pass, `why`
#: and the doctor read the same refusals.
_TRANSIENT_TEXTS = (
    ("held for resumes", "host reserve"),
    ("repo cap", "repo cap"),
    ("project ceiling", "project ceiling"),
    ("ceiling", "project ceiling"),
    ("host full", "host full"),
    ("host saturated", "host full"),
    ("host load", "host load"),
    ("daily start cap", "daily start cap"),
    ("day cap", "daily start cap"),
    ("quota", "provider quota"),
    ("exhausted", "provider quota"),
    ("no live provider", "provider quota"),
    ("rate limit", "GitHub pacer"),
    ("rate_limit", "GitHub pacer"),
    ("rate-limit", "GitHub pacer"),
    ("ratelimited", "GitHub pacer"),
    ("pacer", "GitHub pacer"),
    ("throttl", "GitHub pacer"),
)


def transient_text(text) -> str | None:
    """The waiting note for a launch-refusal text, or None. Pure.

    A lost race is never a wait: another party may own the ticket, and
    the caller keeps the claim for it. A resource-share refusal names
    itself with "over its ... share". Anything else reads through the
    one needle table above, so a dead manager or a usage error stays
    ticket-level instead of waiting on a slot that never frees.
    """
    low = text.lower() if isinstance(text, str) else ""
    if "race lost" in low:
        return None
    if "over its" in low and "share" in low:
        return "resource share"
    for needle, note in _TRANSIENT_TEXTS:
        if needle in low:
            return note
    return None


def transient_note(code, reason) -> str | None:
    """The waiting note for one skipped row, or None when not transient. Pure.

    Capacity codes read transient whatever the reason says; the launch
    bucket (every late admission, resource, quota and pacer refusal
    lands there) reads through the refusal text, so a lost race and a
    dead manager stay ticket-level while a cap, share, quota or pacer
    refusal waits. A `waiting` skip (a ticket inside its backoff) reads
    its parenthesized kind the same way. Anything else is ticket state,
    never a wait.

    Deliberately narrower than `classify_refusal` above: the watchdog
    counts any pressure (a low disk, an unrecognized launch error)
    toward starvation, while a wait promises a retry on the same
    ticket, so only refusals that clear by themselves wait.
    """
    if code in TRANSIENT_CODES:
        return TRANSIENT_NOTES[code]
    if code == "launch":
        return transient_text(reason)
    if code == "waiting":
        return _WAITING_NOTES.get(waiting_kind(reason))
    return None


def summarize(
    rows,
    *,
    started,
    live,
    cap,
    seen=None,
    requests_spent=None,
    requests_cap=None,
    rest_exhausted=False,
    paused=None,
) -> dict:
    """One pass-log line (without `at`) from the pass's decided rows. Pure.

    `rows` are `(verdict, code, reason)` triples. A row the pass
    started counts as startable; a skip counts as startable only with a
    capacity cause, which it then feeds. A spent request allowance adds
    its cause once: the sync stopped reading boards early, so waiting
    tickets may never even have reached the gate. Exhaustion alone
    never pressures: with no decided-startable row the line still
    reads `startable=0`, so the verdict stays idle-ok rather than
    alarming on repos the pass never read. Only the top causes are
    kept, by count then ticket order.
    """
    rows = list(rows)
    counts: dict[str, int] = {}
    startable = 0
    for verdict, code, reason in rows:
        if verdict != "skip":
            startable += 1
            continue
        cause = classify_refusal(code, reason)
        if cause is None:
            continue
        startable += 1
        counts[cause] = counts.get(cause, 0) + 1
    if rest_exhausted:
        counts["requests"] = counts.get("requests", 0) + 1
    ordered = sorted(counts, key=lambda cause: (-counts[cause], CAUSES.index(cause)))
    return {
        "seen": len(rows) if seen is None else seen,
        "startable": startable,
        "started": started,
        "live": live,
        "cap": cap,
        "requests_spent": requests_spent,
        "requests_cap": requests_cap,
        "causes": {cause: counts[cause] for cause in ordered[:_TOP_CAUSES]},
        "paused": paused,
    }


def paused_line(previous, *, at, reason) -> dict:
    """One pass-log line for a paused pass, carrying the last numbers. Pure.

    A paused pass gates nothing, so it carries the previous line's
    numbers forward with its pause reason, and zeros with no previous
    line: the verdict judges the carried pressure, and a fleet paused
    while idle never pressures. The operator sees the carry in the
    doctor detail, which always names the pause.
    """
    carried = dict(previous) if isinstance(previous, dict) else {}
    line = summarize([], started=0, live=0, cap=None)
    for name in ("seen", "startable", "started", "live", "cap", "requests_spent", "requests_cap"):
        if isinstance(carried.get(name), (int, float)) and not isinstance(carried.get(name), bool):
            line[name] = carried[name]
    line["at"] = at
    line["causes"] = {"pause": 1}
    line["paused"] = reason
    return line


def pressured(record) -> bool:
    """Whether one pass line shows idle capacity while work waits. Pure."""
    startable = record.get("startable")
    live = record.get("live")
    if (
        not isinstance(startable, int)
        or isinstance(startable, bool)
        or startable <= 0
        or not isinstance(live, int)
        or isinstance(live, bool)
    ):
        return False
    cap = record.get("cap")
    if cap is None:
        ceiling = startable
    elif isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 0:
        return False
    else:
        ceiling = min(cap, startable)
    return live < ceiling


def dominant_cause(counts) -> str:
    """The leading cause over summed per-pass cause counts. Pure.

    The largest count wins; ties follow the ticket's cause order, so
    the verdict is stable no matter which pass named what first. No
    counts at all reads `no-eligible-work`: the fleet pressures but
    the loop named no capacity.
    """
    best = "no-eligible-work"
    best_count = 0
    for cause in CAUSES:
        count = counts.get(cause, 0)
        if isinstance(count, int) and not isinstance(count, bool) and count > best_count:
            best = cause
            best_count = count
    return best


def verdict(records, *, passes) -> tuple:
    """`("starved", cause)` or `("idle-ok", None)` over trailing pass lines. Pure.

    Starved while the last `passes` lines all pressure; anything else
    (too few lines, a quiet pass, a caught-up pass) reads idle-ok, so
    a ticket-less fleet is never an incident. The cause dominates over
    the whole window, not just the newest line.
    """
    window = list(records)[-passes:] if passes > 0 else []
    if len(window) < passes or passes <= 0:
        return ("idle-ok", None)
    if not all(pressured(line) for line in window):
        return ("idle-ok", None)
    totals: dict[str, int] = {}
    for line in window:
        causes = line.get("causes")
        if not isinstance(causes, dict):
            continue
        for cause, count in causes.items():
            if cause in CAUSES and isinstance(count, int) and not isinstance(count, bool):
                totals[cause] = totals.get(cause, 0) + count
    return ("starved", dominant_cause(totals))


def update_read_starvation(previous, starved_now, *, passes, at) -> dict:
    """The read-starvation record after one pass: `{"passes", "starved"}`. Pure.

    `previous` is the last record (None or unusable reads as none);
    `starved_now` maps each project starved of its read share this
    pass to its carried repo count. A still-starved project counts
    one more consecutive pass; a recovered one clears; a pass with
    nothing starved clears the whole record, so recovery is quiet.
    `passes` is the consecutive-pass threshold the doctor judges the
    counts against, `at` the pass time stamped on each entry. Counts
    that are not usable integers read as zero repos, and a project
    entry that is not usable restarts at one.
    """
    prior = previous.get("starved") if isinstance(previous, dict) else None
    prior = prior if isinstance(prior, dict) else {}
    current = {}
    for name, carried in dict(starved_now or {}).items():
        old = prior.get(name)
        consecutive = old.get("consecutive") if isinstance(old, dict) else None
        if isinstance(consecutive, bool) or not isinstance(consecutive, int) or consecutive < 1:
            consecutive = 1
        else:
            consecutive += 1
        if isinstance(carried, bool) or not isinstance(carried, int) or carried < 0:
            carried = 0
        current[name] = {"consecutive": consecutive, "repos": carried, "at": at}
    return {"passes": passes, "starved": current}


def update_pacer_starvation(previous, starved_now, *, passes, at) -> dict:
    """The pacer-starvation record after one pass: `{"passes", "starved"}`. Pure.

    `previous` is the last record (None or unusable reads as none);
    `starved_now` is whether a pass step ended early at the shared
    bucket's loop reserve this pass (the pacer refusal). A starved
    pass counts one more consecutive pass; a clean pass clears the
    whole record, so recovery is quiet. `passes` is the
    consecutive-pass threshold the doctor judges the count against,
    `at` the pass time. The shape mirrors the per-project
    read-starvation record, so the doctor row reads the same way.
    """
    prior = previous if isinstance(previous, dict) else None
    starred = prior.get("starved") if isinstance(prior, dict) else None
    starred = starred if isinstance(starred, dict) else {}
    old = starred.get("pacer")
    consecutive = old.get("consecutive") if isinstance(old, dict) else None
    if isinstance(consecutive, bool) or not isinstance(consecutive, int) or consecutive < 1:
        consecutive = 1
    else:
        consecutive += 1
    if not starved_now:
        return {"passes": passes, "starved": {}}
    return {"passes": passes, "starved": {"pacer": {"consecutive": consecutive, "at": at}}}


def detail_for(cause, *, startable, live, cap, passes) -> str:
    """The one starvation sentence the doctor, `why` and notify share. Pure."""
    words = _CAUSE_WORDS.get(cause, cause)
    slots = str(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else "uncapped"
    return (
        f"fleet starved ({words}): {startable} waiting, "
        f"{live} live of {slots} slots ({passes} passes)"
    )


def fix_for(cause) -> str:
    """The one fix line for a starvation cause. Pure."""
    return _CAUSE_FIX.get(cause, _CAUSE_FIX["no-eligible-work"])


def render_notification(kind, *, cause, detail, fix) -> tuple:
    """The `(text, key)` notification for an episode. Pure.

    The key mirrors the docs/24 dedupe key `(category, ref, state)`; the
    text carries the detail and the one fix line, so every surface
    announces the same words.
    """
    if kind == "failed-pass":
        key = ("failed-pass", "loop", "failing")
        head = "korapy drive: the dispatch loop is failing"
    else:
        key = ("starvation", cause or "unknown", "starving")
        head = "korapy drive: the fleet is starving"
    return (f"{head}\n{detail}\nfix: {fix}", key)


def _checked_number(entry, name, lineno, path):
    value = entry.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})")
    return value


def read_pass_lines(path) -> list:
    """The validated pass lines, oldest first. Pure reads, file excepted.

    A missing log reads empty (a fleet with no passes yet). A corrupt
    line raises `StarveError` naming the path and line, so the doctor
    fails closed with the exact message.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = handle.read().splitlines()
    except FileNotFoundError:
        return []
    lines = []
    for lineno, text in enumerate(raw, 1):
        if not text.strip():
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})") from None
        if not isinstance(entry, dict):
            raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})") from None
        for name in ("at", "seen", "startable", "started", "live"):
            _checked_number(entry, name, lineno, path)
        cap = entry.get("cap")
        if cap is not None and (
            isinstance(cap, bool) or not isinstance(cap, (int, float)) or cap < 0
        ):
            raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})")
        for name in ("requests_spent", "requests_cap"):
            value = entry.get(name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})")
        causes = entry.get("causes")
        if not isinstance(causes, dict) or any(
            cause not in CAUSES
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count < 1
            for cause, count in causes.items()
        ):
            raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})")
        paused = entry.get("paused")
        if paused is not None and not isinstance(paused, str):
            raise StarveError(f"starvation pass log {path} is corrupt (line {lineno})")
        lines.append(
            {
                "at": entry["at"],
                "seen": entry["seen"],
                "startable": entry["startable"],
                "started": entry["started"],
                "live": entry["live"],
                "cap": cap,
                "requests_spent": entry.get("requests_spent"),
                "requests_cap": entry.get("requests_cap"),
                "causes": dict(causes),
                "paused": paused,
            }
        )
    return lines


def append_pass_line(path, line) -> None:
    """Append one pass line, keeping the log bounded. Pure write.

    Only the trailing window feeds the verdict and the doctor reads
    the episode state, so dropping older lines removes nothing any
    reader needs.
    """
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    try:
        with open(path, encoding="utf-8") as handle:
            live = [text for text in handle.read().splitlines() if text.strip()]
    except FileNotFoundError:
        live = []
    live.append(json.dumps(line, sort_keys=True))
    trimmed = live[-PASS_LOG_MAX:]
    paths.atomic_write_text(path, "".join(text + "\n" for text in trimmed))


#: The UTC calendar date of `at`, the failure counter's key: the one
#: resolver in `korapy.drivestate`, aliased here like `korapy.drive`
#: does, so the watchdog reads the same day as the day counter.
_day_string = drivestate._day_string


def load_state(path):
    """The recorded episode, None when missing or cleared. Pure read.

    Raises `StarveError` with the exact message the doctor reports
    when the state is unreadable or corrupt.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError:
        raise StarveError(f"starvation notify state {path} is unreadable") from None
    if not text.strip():
        return None
    try:
        state = json.loads(text)
    except ValueError:
        raise StarveError(f"starvation notify state {path} is corrupt") from None
    if not isinstance(state, dict) or state.get("kind") not in ("starvation", "failed-pass"):
        raise StarveError(f"starvation notify state {path} is corrupt") from None
    return state


def save_state(path, state) -> None:
    """Record the episode, atomically."""
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    paths.atomic_write_text(path, json.dumps(state, sort_keys=True) + "\n")


def clear_state(path) -> None:
    """Drop the episode: a missing file already reads cleared."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _carried_starvation(state):
    """The live starvation episode a failed pass interrupted, or None.

    A failure carries the episode it displaced so the next starved
    pass resumes it (keeping `since` and the renotify clock) instead
    of opening a duplicate episode with a fresh notification.
    """
    if not isinstance(state, dict):
        return None
    if state.get("kind") == "starvation":
        return state
    if state.get("kind") == "failed-pass":
        inner = state.get("starvation")
        if isinstance(inner, dict) and inner.get("kind") == "starvation":
            return inner
    return None


def update_on_pass(state, *, verdict, cause, at, startable, live, cap, passes, renotify_s) -> tuple:
    """The `(state, notify)` after one pass line: the episode step. Pure.

    A starved verdict sets (or continues) the starvation episode and
    notifies once per episode plus once per renotify window; a changed
    cause starts a new episode. A starved pass after a failure resumes
    the episode the failure carried, when the cause matches. Any other
    verdict clears the episode: the loop proved itself alive by
    gating, so recovery is quiet. `notify` is `(text, key)` or None.
    """
    if verdict != "starved":
        return (None, None)
    detail = detail_for(cause, startable=startable, live=live, cap=cap, passes=passes)
    fix = fix_for(cause)
    prior = _carried_starvation(state)
    continued = (
        isinstance(prior, dict)
        and prior.get("kind") == "starvation"
        and prior.get("cause") == cause
    )
    if continued:
        assert isinstance(prior, dict)
        episode = dict(prior)
        episode.update(
            {"detail": detail, "fix": fix, "startable": startable, "live": live, "cap": cap}
        )
    else:
        episode = {
            "kind": "starvation",
            "cause": cause,
            "detail": detail,
            "fix": fix,
            "since": at,
            "notified_at": None,
            "startable": startable,
            "live": live,
            "cap": cap,
        }
    notified_at = episode.get("notified_at")
    if isinstance(notified_at, (int, float)) and not isinstance(notified_at, bool):
        if at - notified_at < renotify_s:
            return (episode, None)
    episode["notified_at"] = at
    return (episode, render_notification("starvation", cause=cause, detail=detail, fix=fix))


def update_on_failure(state, *, at, exit_code, renotify_s) -> tuple:
    """The `(state, notify)` after one failed pass: the failure step. Pure.

    Counts today's failures (UTC, like the day counter) and notifies
    once per episode plus once per renotify window, through the same
    episode shape the starvation path announces. A failure displacing
    a live starvation episode carries it, so the next starved pass
    resumes the same episode instead of notifying twice. Re-examining
    one pass end changes nothing and notifies nothing.
    """
    today = _day_string(at)
    failures = []
    prior = _carried_starvation(state)
    if isinstance(state, dict) and state.get("kind") == "failed-pass":
        for stamp in state.get("failures") or ():
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                if _day_string(stamp) == today:
                    failures.append(stamp)
        if at in failures:
            return (state, None)
    failures.append(at)
    count = len(failures)
    noun = "time" if count == 1 else "times"
    if exit_code is None:
        detail = f"drive pass died {count} {noun} today (no pass end)"
    else:
        detail = f"drive pass failed {count} {noun} today (last exit {exit_code})"
    continued = isinstance(state, dict) and state.get("kind") == "failed-pass"
    episode = {
        "kind": "failed-pass",
        "cause": "failed-pass",
        "detail": detail,
        "fix": _FAILED_PASS_FIX,
        "since": failures[0],
        # `continued` already proves `state` a dict (set above), so no re-test.
        "notified_at": state.get("notified_at") if continued else None,
        "failures": failures,
        "exit": exit_code,
    }
    if prior is not None:
        episode["starvation"] = dict(prior)
    notified_at = episode["notified_at"]
    if isinstance(notified_at, (int, float)) and not isinstance(notified_at, bool):
        if at - notified_at < renotify_s:
            return (episode, None)
    episode["notified_at"] = at
    return (
        episode,
        render_notification(
            "failed-pass", cause="failed-pass", detail=detail, fix=_FAILED_PASS_FIX
        ),
    )


def last_pass_outcome(journal_path):
    """The `(end, dangling_start)` the failure hook judges. Lenient reads.

    `end` is the last `pass_end` entry (`{"at", "exit"}`) or None;
    `dangling_start` is a `pass_start` newer than it, or None. Blank
    and corrupt lines are skipped like the area report reads the same
    journal. A missing journal raises, so the hook fails loud instead
    of staying quiet about a loop that never recorded a pass.
    """
    with open(journal_path, encoding="utf-8") as handle:
        raw = handle.read().splitlines()
    end = None
    dangling = None
    for text in raw:
        if not text.strip():
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        event = entry.get("event")
        if event == "pass_end":
            code = entry.get("exit")
            if isinstance(code, bool) or not isinstance(code, int):
                continue
            end = {"at": float(at), "exit": code}
            dangling = None
        elif event == "pass_start":
            if end is None or float(at) > end["at"]:
                dangling = float(at)
    return (end, dangling)
