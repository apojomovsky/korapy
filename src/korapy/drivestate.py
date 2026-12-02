"""The drive's host state: lock, journal, day count, pause, timer, status.

One fact, one place for every file the pass and its readers share:
the single-instance lock, the journal directory and file, the pause
file, the day counter, the user timer identity and state, and the
read-only `drive_status` view the snapshot builds. The dispatch pass
(`korapy.drive`) and the operator verbs take these from here, never
through the module that launches and stops agents.
"""

import contextlib
import datetime
import errno
import fcntl
import json
import os
import time
from collections.abc import Callable

from korapy import freeze, paths, settings, units

settings.register(
    "drive.max_starts_per_day",
    int,
    50,
    "real starts one dispatch pass may launch per calendar day (plans never count)",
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
        os.makedirs(directory, exist_ok=True)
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
        try:
            with open(hard_path, encoding="utf-8") as handle:
                hard_text = handle.read()
        except FileNotFoundError:
            pass
        else:
            first = hard_text.splitlines()[0].strip() if hard_text.splitlines() else ""
            return first if first else "paused by operator"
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
        os.makedirs(directory, exist_ok=True)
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
):
    """The `snapshot` drive section from host state (pure reads).

    Raises JournalError when the journal is missing or corrupt, so the
    section reports a section error instead of crashing. A missing day
    counter reads as zero starts; a corrupt one raises too. A corrupt
    freeze file never raises here: the section reports it as an
    unreadable freeze holding the pause, so the dashboard names it.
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
    skipped: dict[str, int] = {}
    waits: list[dict[str, str]] = []
    for item in tail:
        if item["event"] == "skip":
            code = item.get("code") or "skip"
            skipped[str(code)] = skipped.get(str(code), 0) + 1
            # One named wait per skipped ticket, in journal order: the
            # plan band names the ticket and the reason instead of a
            # bare count. Entries keep the journal's own words; the
            # dashboard strips the ticket prefix when it renders.
            waits.append(
                {
                    "ticket": item.get("ticket"),
                    "code": str(code),
                    "reason": item.get("reason"),
                }
            )
    today = _day_string(now)
    used = read_day_count(day_path, today)
    frozen = False
    freeze_until: list = []
    freeze_error = None
    try:
        reason = pause_reason(pause_path, freeze_path, hard_path=hard_pause_path)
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
        except OSError:
            reason = None
        if reason is None:
            reason = f"freeze unreadable: {err}"
    return {
        "last_pass_at": tail[0]["at"],
        "last_pass_end_at": end["at"] if end is not None else None,
        "last_exit": end["exit"] if end is not None else None,
        "lock_held": check_lock(lock_path),
        "paused": reason is not None,
        "pause_reason": reason,
        "pause_file": PAUSE_NAME,
        "frozen": frozen,
        "freeze_until": freeze_until,
        "freeze_file": freeze.FREEZE_NAME,
        "freeze_error": freeze_error,
        "starts_today": used,
        "starts_remaining": max(0, max_starts - used),
        "max_starts_per_day": max_starts,
        "started": sum(1 for item in tail if item["event"] == "start"),
        "skipped_by_reason": skipped,
        "waits": waits,
        "released": sum(1 for item in tail if item["event"] == "release"),
        "gave_up": sum(1 for item in tail if item["event"] == "give_up"),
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
            os.makedirs(parent, exist_ok=True)
        except OSError as err:
            raise LockError(f"cannot set up the drive lock: {err}")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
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

#: Timeout for the read-only `systemctl is-enabled` query and for the
#: install step's `daemon-reload` and `enable` calls.
TIMER_TIMEOUT_S = 30

#: How long the manager waits for the pass to start before killing it:
#: three times the shipped gap, so a hung seam surfaces instead of
#: freezing dispatch silently. The doctor names the same bound for its
#: stale-pass row.
SERVICE_TIMEOUT_START_SEC = 900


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
    """
    import subprocess

    try:
        proc = run(["systemctl", "--user", "is-enabled", TIMER_NAME], timeout=TIMER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as err:
        raise units.Unreachable(f"cannot ask whether {TIMER_NAME} is enabled: {err}") from err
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
