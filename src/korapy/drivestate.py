"""The drive's host state: lock, journal, day count, pause, timer, status.

One fact, one place for every file the pass and its readers share:
the single-instance lock, the journal directory and file, the pause
file, the day counter, the user timer identity and state, the unit
files with the failure-hook verdict, and the read-only `drive_status`
view the snapshot builds. The dispatch pass (`korapy.drive`) and the
operator verbs take these from here, never through the module that
launches and stops agents.
"""

import contextlib
import datetime
import errno
import fcntl
import json
import os
import re
import time
from collections.abc import Callable

from korapy import freeze, paths, pause, settings, units

settings.register(
    "drive.max_starts_per_day",
    int,
    50,
    "fresh starts one dispatch pass may launch per calendar day "
    "(0 means no cap; only start and research launches count, never a "
    "resume, fix, review or restart; plans never count; the quota gate "
    "and the host budget are the real brakes)",
)

#: The lock file inside the state dir.
LOCK_NAME = "drive.lock"


class LockHeld(Exception):
    """Another pass holds the drive lock (exit 2)."""

    exit_code = 2


class LockError(Exception):
    """The lock could not be set up: bad directory or file (exit 4)."""

    exit_code = 4


def lock_path():
    """The single-instance lock file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), LOCK_NAME)


#: Safety and observability state. The journal lives in its own
#: directory; the pause file and the day counter sit beside the lock in
#: the state dir, each resolved here and nowhere else.
DRIVE_DIRNAME = "drive"
JOURNAL_NAME = "journal.jsonl"
JOURNAL_ARCHIVE_PREFIX = "journal-"
JOURNAL_MAX = 500
ARCHIVE_KEEP_DAYS = 14
PAUSE_NAME = "drive.pause"
HARD_PAUSE_NAME = "drive.pause.hard"
DAY_NAME = "drive.starts.json"
BACKFILL_DAY_NAME = "backfill-day.json"
STARVE_NAME = "starve.jsonl"
STARVE_STATE_NAME = "starve-state.json"
DASHBOARD_API_STATE_NAME = "dashboard-api.json"
READ_STARVATION_NAME = "read-starvation.json"
PACER_STARVATION_NAME = "pacer-starvation.json"
PUSH_NOTICES_NAME = "drive-push-notices.json"

#: Skip codes the drive writes for its own limits: the daily start
#: cap and the provider allowance gate. Stable strings: callers branch
#: on them. The one owner of this vocabulary; the pass, the needs-you
#: list and the watchdog read through here, never a re-spelled literal.
DAY_CAP_CODE = "cap"
QUOTA_CODE = "quota"


class JournalError(Exception):
    """Drive safety state is missing or unreadable (exit 4 at the loop)."""


def drive_dir():
    """The drive journal directory: inside the state dir."""
    return os.path.join(paths.state_dir(), DRIVE_DIRNAME)


def journal_path(base=None):
    """The live drive journal file, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), JOURNAL_NAME)


def pause_path():
    """The pause file: inside the state dir."""
    return os.path.join(paths.state_dir(), PAUSE_NAME)


def hard_pause_path():
    """The hard pause file: inside the state dir, beside the soft one.

    The only hard-pause path join (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), HARD_PAUSE_NAME)


def day_path():
    """The day counter file: inside the state dir."""
    return os.path.join(paths.state_dir(), DAY_NAME)


def starve_path(base=None):
    """The starvation pass log: one numeric line per pass, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), STARVE_NAME)


def starve_state_path(base=None):
    """The starvation episode and notify state, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), STARVE_STATE_NAME)


def dashboard_api_state_path(base=None):
    """The dashboard API outage state, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), DASHBOARD_API_STATE_NAME)


def read_starvation_path(base=None):
    """The per-project read-starvation record, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), READ_STARVATION_NAME)


def pacer_starvation_path(base=None):
    """The pacer-starvation record, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), PACER_STARVATION_NAME)


def push_notice_path():
    """The push-notice state file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), PUSH_NOTICES_NAME)


def load_push_notices(path):
    """The push notices by `(repo, number)`, tolerant of a missing file.

    A missing or corrupt file reads as empty: the notice self-heals on
    the next ahead resume. Each entry is `{"at", "ahead"}`: the last
    push-notice resume time and the unpushed count it observed. Entries
    from before the count was recorded read with `None`, so the Doing
    line never prints a made-up number.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    found = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        repo, sep, number = key.rpartition("#")
        if not sep or not repo or not number.isdigit():
            continue
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        ahead = entry.get("ahead")
        if isinstance(ahead, bool) or not isinstance(ahead, int) or ahead < 0:
            ahead = None
        found[(repo, int(number))] = {"at": float(at), "ahead": ahead}
    return found


def save_push_notices(path, saved):
    """Persist the push notices, atomically. Raises OSError."""
    raw = {f"{repo}#{number}": entry for (repo, number), entry in (saved or {}).items()}
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps(raw, sort_keys=True))


def backfill_day_path(base=None):
    """The backfill release count, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), BACKFILL_DAY_NAME)


#: The UTC-day counter for the needs-triage self-release.
TRIAGE_RELEASE_DAY_NAME = "triage-release-day.json"


def triage_release_day_path(base=None):
    """The triage-release count, under `base` or the drive dir."""
    return os.path.join(base if base is not None else drive_dir(), TRIAGE_RELEASE_DAY_NAME)


def _day_string(now):
    """The UTC calendar date of `now`, the day counter's key."""
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date().isoformat()


def _archive_stamp(entry_at, today):
    """The archive date for one journal line: its own date, else today."""
    if isinstance(entry_at, bool):
        return today
    if isinstance(entry_at, (int, float)):
        try:
            return (
                datetime.datetime.fromtimestamp(entry_at, datetime.timezone.utc).date().isoformat()
            )
        except (OverflowError, OSError, ValueError):
            return today
    return today


def _rotate_journal(live, directory, today):
    """Rotation inside the append: past the max, oldest move to archives.

    Archives are `journal-YYYY-MM-DD.jsonl` by entry date; archives older
    than two weeks are deleted. Unparseable lines keep today's date, so
    rotation never drops what it cannot read.
    """
    pruned: list[str] = []
    if len(live) <= JOURNAL_MAX:
        return live, pruned
    rest = live[: len(live) - JOURNAL_MAX]
    kept = live[len(live) - JOURNAL_MAX :]
    by_date: dict[str, list[str]] = {}
    for line in rest:
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        stamp = _archive_stamp(entry.get("at"), today) if isinstance(entry, dict) else today
        by_date.setdefault(stamp, []).append(line)
    for stamp, rows in sorted(by_date.items()):
        path = os.path.join(directory, f"{JOURNAL_ARCHIVE_PREFIX}{stamp}.jsonl")
        with open(path, "a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(row + "\n")
        pruned.append(os.path.basename(path))
    try:
        names = os.listdir(directory)
    except OSError:
        names = []
    for name in names:
        if not (name.startswith(JOURNAL_ARCHIVE_PREFIX) and name.endswith(".jsonl")):
            continue
        stamp = name[len(JOURNAL_ARCHIVE_PREFIX) : -len(".jsonl")]
        try:
            file_day = datetime.date.fromisoformat(stamp)
        except ValueError:
            continue
        if (datetime.date.fromisoformat(today) - file_day).days > ARCHIVE_KEEP_DAYS:
            try:
                os.remove(os.path.join(directory, name))
            except OSError:
                continue
            pruned.append(name)
    return kept, pruned


def log_event(path, event):
    """Append one JSON object line to the drive journal, rotating as needed."""
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    try:
        with open(path, encoding="utf-8") as handle:
            live = [line for line in handle.read().splitlines() if line.strip()]
    except FileNotFoundError:
        live = []
    today = _archive_stamp(event.get("at"), _day_string(time.time()))
    live.append(json.dumps(event, sort_keys=True))
    live, _ = _rotate_journal(live, directory or ".", today)
    paths.atomic_write_text(path, "".join(line + "\n" for line in live))


def pause_reason(path, freeze_path=None, hard_path=None):
    """The effective pause reason: hard pause, pause file, freeze, else None.

    One resolver for every reader: the dispatch pass, the snapshot and
    the dashboard all ask here, so a freeze holds the same pause with
    no second flag. The hard pause wins over the soft one, and the
    operator pause wins over the freeze when both stand.
    """
    if hard_path is not None:
        hard = pause.hard_holds(hard_path)
        if hard is not None:
            return hard
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        pass
    else:
        first = text.splitlines()[0].strip() if text.splitlines() else ""
        return first if first else "paused by operator"
    if freeze_path is not None:
        return freeze.active_reason(freeze_path)
    return None


def resolve_max_starts(raw):
    """The effective daily start cap: an int, or None when disabled. Pure.

    The one resolver for every reader (the dispatch pass, the drive
    status, the doctor): 0 disables the cap, a positive integer caps
    fresh starts per UTC calendar day, and anything else (including a
    negative value) raises ValueError, which the pass reports as a
    usage error (exit 4).
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"drive.max_starts_per_day must be an integer, not {raw!r}")
    if raw < 0:
        raise ValueError("drive.max_starts_per_day must not be negative")
    return None if raw == 0 else raw


def day_cap_attention(*, used, cap, held=0):
    """The shared cap-blocked wording for the pass and the doctor. Pure.

    None while the cap is off (`cap` None), while starts remain, or
    while the cap holds nothing (`held` 0): the row names a block only
    while it holds otherwise-startable candidates, so reaching the cap
    exactly at pass end with only exempt kinds left reads as at-cap,
    never blocking. Otherwise a `{"detail", "fix"}` pair naming the
    setting, the count and the UTC-midnight reset, so the pass summary
    line and the doctor `drive-cap` row never disagree. `held` is how
    many otherwise-startable candidates the cap held (0 when read
    between passes). Anything wrong-typed reads as not blocking, never
    a row.
    """
    if cap is None:
        return None
    if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
        return None
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        return None
    if isinstance(held, bool) or not isinstance(held, int) or held < 0:
        return None
    if used < cap:
        return None
    if held == 0:
        return None
    noun = "candidate" if held == 1 else "candidates"
    return {
        "detail": (
            f"daily start cap reached ({used}/{cap} starts today, "
            f"drive.max_starts_per_day={cap}): {held} {noun} held, "
            "resets at UTC midnight"
        ),
        "fix": ("wait for the UTC-day rollover, or set drive.max_starts_per_day = 0 for no cap"),
    }


def read_day_count(path, today):
    """Starts already launched on `today`: 0 when absent or a prior date."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as err:
        raise JournalError(f"day counter {path} is unreadable: {err}") from None
    if not isinstance(data, dict) or data.get("date") != today:
        return 0
    starts = data.get("starts")
    if isinstance(starts, bool) or not isinstance(starts, int) or starts < 0:
        raise JournalError(f"day counter {path} is corrupt")
    return starts


def write_day_count(path, today, count):
    """Record `count` starts launched on `today`, atomically."""
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    payload = json.dumps({"date": today, "starts": count}, sort_keys=True) + "\n"
    paths.atomic_write_text(path, payload)


def check_lock(path):
    """Whether another pass holds the drive lock now: read-only.

    A missing lock file means no holder. Only contention reads held;
    any other lock failure raises.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        try:
            _flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            if err.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return True
            raise
    finally:
        os.close(fd)
    return False


def orphan_release_count(events) -> int:
    """The orphan releases in these drive journal events. Pure.

    The snapshot `released` count, matching the pass's own `released`
    counter (the claiming pass counts orphan recovery only): release
    events carry their cause (`orphan`, `reviewed`, `takeover`,
    `stuck`, `research`), and only `orphan` counts. Anything else (a
    start, skip, restart, give-up, or a release of another cause, or an
    untagged release of unknown kind) counts nothing.
    """
    return sum(
        1 for item in events if item.get("event") == "release" and item.get("cause") == "orphan"
    )


def skip_code(event) -> str:
    """The reason code one `skip` journal event counts under. Pure.

    Always a string, since the counts are JSON object keys: a code the
    journal holds as another type reads as its text, and a missing or
    empty one reads as `skip`.
    """
    return str(event.get("code") or "skip")


def skipped_by_reason(events) -> dict[str, int]:
    """Per-reason skip counts over drive journal events. Pure.

    The one count behind both `pass_end` summaries (clean and crashed)
    and the `drive_status` view, so the journal and the view never
    disagree. Rows the claim path decided but never launched (a pass
    with no launcher) count as skips, exactly as they were journaled.
    """
    skipped: dict[str, int] = {}
    for item in events:
        if item.get("event") == "skip":
            code = skip_code(item)
            skipped[code] = skipped.get(code, 0) + 1
    return skipped


def drive_status(
    *,
    now,
    max_starts,
    journal_path,
    pause_path,
    hard_pause_path=None,
    freeze_path=None,
    day_path,
    lock_path,
    period_s=None,
):
    """The `snapshot` drive section from host state (pure reads).

    Raises JournalError when the journal is missing or corrupt, so the
    section reports a section error instead of crashing. A missing day
    counter reads as zero starts; a corrupt one raises too. A corrupt
    freeze file never raises here: the section reports it as an
    unreadable freeze holding the pause, so the dashboard names it.
    `max_starts` is the raw setting, resolved through
    `resolve_max_starts`: 0 reports no cap (`max_starts_per_day` and
    `starts_remaining` None), a negative one raises ValueError.
    `pause_kind` names the standing operator pause file (`"hard"` or
    `"soft"`, None when neither stands, even while a freeze holds,
    which the `frozen` flag reports instead). `period_s` is the
    resolved `drive.period` in seconds, carried for the plan
    countdown; None (the default) reads the shipped gap.
    `branch_readings` is the last journaled per-repo default-branch
    words map for the TUI status segment ({} when no pass journaled
    one yet, e.g. the gate never ran).
    """
    try:
        with open(journal_path, encoding="utf-8") as handle:
            raw = handle.read().splitlines()
    except FileNotFoundError:
        raise JournalError(f"no drive passes recorded yet ({journal_path})") from None
    entries = []
    for lineno, line in enumerate(raw, 1):
        if not line.strip():
            continue
        try:
            data = json.loads(line)
        except ValueError:
            raise JournalError(f"drive journal {journal_path} line {lineno} is not JSON") from None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("event"), str)
            or isinstance(data.get("at"), bool)
            or not isinstance(data.get("at"), (int, float))
        ):
            raise JournalError(
                f"drive journal {journal_path} line {lineno} is not a drive entry"
            ) from None
        if data["event"] == "pass_end":
            exit_code = data.get("exit")
            if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                raise JournalError(
                    f"drive journal {journal_path} line {lineno} pass_end has no exit"
                ) from None
        entries.append(data)
    starts = [index for index, item in enumerate(entries) if item["event"] == "pass_start"]
    if not starts:
        raise JournalError(f"drive journal {journal_path} records no pass")
    tail = entries[starts[-1] :]
    ends = [item for item in tail if item["event"] == "pass_end"]
    end = ends[-1] if ends else None
    waits: list[dict[str, str]] = []
    readings: dict[str, str] = {}
    for item in tail:
        if item["event"] == "branch_readings":
            # The last pass's per-repo default-branch words for the TUI
            # status segment. A malformed event never replaces the last
            # good map: the pass always journals a string-to-string map,
            # so anything else is a hand edit, ignored, never rendered.
            maybe = item.get("readings")
            if isinstance(maybe, dict) and all(
                isinstance(repo, str) and isinstance(word, str) for repo, word in maybe.items()
            ):
                readings = dict(maybe)
        if item["event"] == "skip":
            # One named wait per skipped ticket, in journal order: the
            # plan band names the ticket and the reason instead of a
            # bare count. Entries keep the journal's own words; the
            # dashboard strips the ticket prefix when it renders.
            waits.append(
                {
                    "ticket": item.get("ticket"),
                    "code": skip_code(item),
                    "reason": item.get("reason"),
                }
            )
    today = _day_string(now)
    used = read_day_count(day_path, today)
    effective = resolve_max_starts(max_starts)
    frozen = False
    freeze_until: list = []
    freeze_error = None
    try:
        reason = pause_reason(pause_path, freeze_path, hard_path=hard_pause_path)
        kind = pause.pause_kind(pause_path, hard_pause_path)
        if freeze_path is not None:
            record = freeze.read_freeze(freeze_path)
            if record is not None:
                frozen = True
                freeze_until = list(record["until"])
    except freeze.FreezeError as err:
        frozen = True
        freeze_error = str(err)
        try:
            reason = pause_reason(pause_path, hard_path=hard_pause_path)
            kind = pause.pause_kind(pause_path, hard_pause_path)
        except OSError:
            reason = None
            kind = None
        if reason is None:
            reason = f"freeze unreadable: {err}"
    return {
        "last_pass_at": tail[0]["at"],
        "last_pass_end_at": end["at"] if end is not None else None,
        "last_exit": end["exit"] if end is not None else None,
        "lock_held": check_lock(lock_path),
        "paused": reason is not None,
        "pause_reason": reason,
        "pause_kind": kind,
        "pause_file": PAUSE_NAME,
        "frozen": frozen,
        "freeze_until": freeze_until,
        "freeze_file": freeze.FREEZE_NAME,
        "freeze_error": freeze_error,
        "starts_today": used,
        "starts_remaining": None if effective is None else max(0, effective - used),
        "max_starts_per_day": effective,
        "started": sum(1 for item in tail if item["event"] == "start"),
        "skipped_by_reason": skipped_by_reason(tail),
        "waits": waits,
        "branch_readings": readings,
        "released": orphan_release_count(tail),
        "gave_up": sum(1 for item in tail if item["event"] == "give_up"),
        "pass_gap_s": period_s,
    }


#: The flock seam: production locks with fcntl, tests assign a fake.
_flock: Callable[[int, int], None] = fcntl.flock


@contextlib.contextmanager
def drive_lock(path):
    """Hold a non-blocking exclusive flock on `path` for the pass.

    Creates the lock file when missing. Raises `LockHeld` only for
    lock contention (`EWOULDBLOCK`, `EAGAIN`, `EACCES`); setup, open
    and other lock failures raise `LockError`. The lock releases when
    the context exits.
    """
    parent = os.path.dirname(path)
    if parent:
        try:
            paths.ensure_dir(parent)
        except OSError as err:
            raise LockError(f"cannot set up the drive lock: {err}")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, paths.FILE_MODE)
    except OSError as err:
        raise LockError(f"cannot open the drive lock {path}: {err}")
    try:
        _flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        os.close(fd)
        if err.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            raise LockHeld(f"another drive pass is already running (lock {path})")
        raise LockError(f"cannot lock {path}: {err}")
    try:
        yield
    finally:
        os.close(fd)


#: The user timer that repeats the dispatch pass, and the service it
#: starts. One fact, one place: the doctor names the same timer, and the
#: install step writes these exact file names.
TIMER_NAME = "korapy-drive.timer"
SERVICE_NAME = "korapy-drive.service"
FAIL_SERVICE_NAME = "korapy-drive-fail.service"

#: The korapy binary the shipped units start, in systemd specifier
#: form: the `make install` location. An install elsewhere edits the
#: installed unit, never this default. The one home of the binary
#: fact: the drive, heartbeat and dashboard-API install steps all
#: render through here, so the three can never disagree.
TIMER_KORAPY_BIN = "%h/.local/bin/korapy"

#: System directories every installed korapy unit keeps on PATH, after
#: the unit binary's own directory. A unit inherits the user
#: manager's thin PATH (no per-user bin dir), so without this line a
#: unit finds `korapy` (absolute `ExecStart`) but nothing it spawns by
#: bare name. The one home of the unit PATH fact: every install step
#: renders through `unit_path_line`, so the units can never disagree.
UNIT_SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def unit_path_value(korapy_bin=TIMER_KORAPY_BIN) -> str:
    """PATH value for an installed unit: the unit binary's own directory first.

    `korapy_bin` is the binary the unit starts (the one binary fact);
    its directory leads, so a unit keeps working when korapy and the
    runtimes share an install dir outside the user bin. The shipped
    `%h` form stays a specifier: never a home path, user name or host.
    """
    return f"{os.path.dirname(korapy_bin)}{os.pathsep}{UNIT_SYSTEM_PATH}"


def unit_path_line(korapy_bin=TIMER_KORAPY_BIN) -> str:
    """The `Environment=PATH=...` unit line for an installed unit. Pure."""
    return f"Environment=PATH={unit_path_value(korapy_bin)}\n"


#: Timeout for the read-only `systemctl is-enabled` query and for the
#: install step's `daemon-reload` and `enable` calls.
TIMER_TIMEOUT_S = 30

#: How long the manager waits for the pass to start before killing it:
#: three times the shipped gap, so a hung seam surfaces instead of
#: freezing dispatch silently. The doctor names the same bound for its
#: stale-pass row.
SERVICE_TIMEOUT_START_SEC = 900

#: One systemd timespan token: a number with an optional unit, the
#: grammar `OnUnitInactiveSec=` parses. A bare number reads as seconds.
#: The one home of this grammar: the install step validates through it
#: and `period_s` converts through it, so the two can never disagree.
#: Public so the install layer reads the same rule without a
#: cross-module private reach.
TIMESPAN_TOKEN = re.compile(
    r"\d+(?:\.\d+)?"
    r"(?:us|usec|µs|ms|msec|s|sec|secs|second|seconds"
    r"|m|min|mins|minute|minutes"
    r"|h|hr|hrs|hour|hours|d|day|days|w|week|weeks"
    r"|M|month|months|y|year|years)?"
)

#: Seconds per systemd timespan unit, for `period_s`: the same units
#: `TIMESPAN_TOKEN` accepts, so a gap the install step takes converts
#: here too. Months and years follow the resource reader's calendar
#: (30 and 365 days); the timer layer never schedules those, but the
#: grammar names them, so they convert instead of failing.
_PERIOD_S = {
    "us": 0.000001,
    "usec": 0.000001,
    "µs": 0.000001,
    "ms": 0.001,
    "msec": 0.001,
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "week": 604800,
    "weeks": 604800,
    "M": 2592000,
    "month": 2592000,
    "months": 2592000,
    "y": 31536000,
    "year": 31536000,
    "years": 31536000,
}


def period_s(period) -> int:
    """Seconds in a `drive.period` gap, for the plan countdown (pure).

    Every whitespace-separated token converts through `_PERIOD_S` and
    the tokens sum, so `"1h 30min"` reads 5400 and a bare number reads
    seconds. A sub-second gap truncates to 0, which the plan band
    reads as an imminent next pass. A token outside the
    `TIMESPAN_TOKEN` grammar raises `ValueError`: the snapshot falls
    back to the shipped gap instead of counting down a gap it cannot
    name.
    """
    if not isinstance(period, str) or not period.strip():
        raise ValueError(f"must be a non-blank timer gap, not {period!r}")
    total = 0.0
    for token in period.split():
        if TIMESPAN_TOKEN.fullmatch(token) is None:
            raise ValueError(f"must be a systemd timespan gap like '5min', not {period!r}")
        match = re.match(r"(\d+(?:\.\d+)?)(.*)$", token)
        if match is None:
            raise ValueError(f"must be a systemd timespan gap like '5min', not {period!r}")
        factor = _PERIOD_S.get(match.group(2) or "s")
        if factor is None:
            raise ValueError(f"must be a systemd timespan gap like '5min', not {period!r}")
        total += float(match.group(1)) * factor
    return int(total)


def timer_state(run=units.default_run) -> str:
    """Whether the user timer is enabled: one of "enabled", "disabled",
    "masked" or "missing". Pure over the `run` seam.

    The enabled words read as "enabled" and the masked words as
    "masked"; "disabled", "static", "indirect", "generated" and
    "transient" read as "disabled"; the known not-installed answers
    read as "missing". A manager that cannot be asked raises
    `units.Unreachable` (exit 3): a missing `systemctl`, a dead bus,
    or an answered state outside those known words, success or not.
    An unknown answer is never guessed at.

    The seam raise maps through the shared `units.run_step`, so this
    probe and the two installs widen together.
    """
    proc = units.run_step(run, ["systemctl", "--user", "is-enabled", TIMER_NAME], TIMER_TIMEOUT_S)
    if proc.returncode == 127:
        detail = (proc.stderr or "").strip() or "systemctl not found (exit 127)"
        raise units.Unreachable(f"cannot ask whether {TIMER_NAME} is enabled: {detail}")
    out = ((proc.stdout or "").strip().split() or [""])[0]
    err_text = (proc.stderr or "").strip()
    if proc.returncode == 0 and out in ("enabled", "enabled-runtime"):
        return "enabled"
    low = f"{out} {err_text}".lower()
    if "failed to connect to bus" in low or "no medium found" in low:
        raise units.Unreachable(f"cannot ask whether {TIMER_NAME} is enabled: {err_text or out}")
    if out in ("masked", "masked-runtime"):
        return "masked"
    if out in (
        "disabled",
        "static",
        "indirect",
        "generated",
        "transient",
    ):
        return "disabled"
    if (
        "failed to get unit file state" in low
        or "could not be found" in low
        or "no such file" in low
    ):
        return "missing"
    raise units.Unreachable(
        f"cannot read the {TIMER_NAME} state: {(err_text or out or proc.returncode)}"
    )


def timer_dir(env=None) -> str:
    """The systemd user unit dir: `systemd/user` under the XDG config home.

    The base resolves through `paths.config_home`, so the fallback and
    the relative-value rule agree with every other XDG dir in one
    place. This is systemd's dir, not one of korapy's, so only this
    join lives here.
    """
    return os.path.normpath(os.path.join(paths.config_home(env), "systemd", "user"))


def unit_paths(env=None) -> tuple:
    """(service path, timer path) the install step writes. Pure."""
    directory = timer_dir(env)
    return os.path.join(directory, SERVICE_NAME), os.path.join(directory, TIMER_NAME)


def fail_unit_path(env=None) -> str:
    """The failure-reporter unit path the install step writes. Pure."""
    return os.path.join(timer_dir(env), FAIL_SERVICE_NAME)


def failure_hook_problem(env=None) -> str | None:
    """Why the installed pass units cannot report a dying loop, or None.

    A unit set installed before the failure reporter still starts
    passes, but its service file names no `OnFailure=` hook, so the
    hook never records a failed-pass episode and the doctor stays
    green while the loop dies nightly. Returns the warning detail
    when the installed service file lacks the shipped hook, or when
    the hook names a reporter unit that is not installed; None when
    no service file is installed or the hook reads complete. An
    unreadable file is not proof of staleness, so it reads as None:
    the timer row still reports what the manager answers.
    """
    service_path, _timer_path = unit_paths(env)
    try:
        with open(service_path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return None
    if f"OnFailure={FAIL_SERVICE_NAME}" not in text:
        return (
            f"the installed {SERVICE_NAME} predates the failure reporter "
            f"(no OnFailure={FAIL_SERVICE_NAME})"
        )
    if not os.path.exists(fail_unit_path(env)):
        return f"the installed {SERVICE_NAME} names {FAIL_SERVICE_NAME} which is not installed"
    return None
