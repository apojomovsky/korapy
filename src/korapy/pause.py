"""The dispatch pause: soft holds, hard stops, resume clears.

A soft pause (`drive.pause`) holds dispatch only: the pass still syncs,
polls the board and runs its other steps. A hard pause
(`drive.pause.hard`) stops the pass before it touches GitHub or agent
state: no sync, no freshness re-read, no mirror, no freeze release, no
claim, no launch, no lock. One of the two files stands at a time;
`write_pause` replaces the other kind, so a mode switch never stacks.

The freeze writes its own pause file through `freezecli`, never here:
a freeze-owned pause stays until `freeze end`, and `clear_pauses`
keeps it. `pause_view` names which pause stands (hard wins over soft,
an operator pause wins over a freeze) with its reason and start, for
`pause --status` and the doctor.
"""

import datetime
import os

from korapy import freeze, paths, settings


def _positive_seconds(value):
    """One configured pause age: anything but a positive integer raises.

    Mirrors the freeze window check: zero would warn on a fresh pause,
    so it is a configuration error, not a quiet always-stale.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"must be a positive integer, not {value!r}")
    return value


#: Default age in seconds after which a standing pause warns in
#: doctor instead of silently blocking dispatch. Matches the freeze
#: window on purpose: both holds go stale on the same clock.
DEFAULT_MAX_AGE_S = freeze.DEFAULT_MAX_AGE_S

settings.register(
    "pause.max_age_s",
    int,
    DEFAULT_MAX_AGE_S,
    "age in seconds after which a standing pause warns in doctor "
    "instead of silently blocking dispatch",
    check=_positive_seconds,
)


def check_max_age(value):
    """Validate a configured pause age (tests pin it to the freeze check)."""
    return _positive_seconds(value)


def _first_line(path):
    """The pause reason in `path`, or None when no pause file stands.

    An empty file reads as the operator fallback, like the soft
    resolver; anything but a missing file that cannot be read raises.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    first = text.splitlines()[0].strip() if text.splitlines() else ""
    return first if first else "paused by operator"


def hard_holds(path):
    """The hard pause reason, or None when no hard pause file stands.

    Raises OSError when the file cannot be read, so the pass fails
    loudly instead of starting on half-read state.
    """
    return _first_line(path)


def _modified_at(path):
    """The file's modification time, or None when it cannot be read."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def pause_kind(pause_path, hard_pause_path):
    """Which operator pause file stands: `"hard"`, `"soft"`, or None.

    Reads the same files `hard_holds` and `pause_view` read, hard
    first: a standing hard file wins over a standing soft one, and a
    missing pair reads None (even while a freeze holds, which the
    status reports through its own flag). Raises OSError when a file
    that stands cannot be read, like the readers above.
    """
    if hard_pause_path is not None and _first_line(hard_pause_path) is not None:
        return "hard"
    if _first_line(pause_path) is not None:
        return "soft"
    return None


def _view(kind, reason, since, now):
    """One pause reading: the start and its age against `now`."""
    age = None
    if isinstance(since, (int, float)) and not isinstance(since, bool):
        age = int(now - since)
    return {"kind": kind, "reason": reason, "since": since, "age_s": age}


def pause_view(pause_path, hard_pause_path, freeze_path, *, now):
    """Which pause stands: kind, reason, start and age, or None.

    Hard wins over soft, an operator pause wins over a freeze; a
    freeze alone reads frozen with its record time. A corrupt freeze
    beside an operator pause still reads the pause, but a corrupt
    freeze alone raises, so the loop holds on broken state loudly.
    """
    hard = _first_line(hard_pause_path)
    if hard is not None:
        return _view("hard", hard, _modified_at(hard_pause_path), now)
    soft = _first_line(pause_path)
    if soft is not None:
        return _view("soft", soft, _modified_at(pause_path), now)
    record = freeze.read_freeze(freeze_path)
    if record is None:
        return None
    return _view("frozen", record["pause_text"], record["created_at"], now)


def pause_iso(since):
    """Epoch seconds as a UTC stamp, or \"unknown\" when it is not time."""
    if isinstance(since, bool) or not isinstance(since, (int, float)):
        return "unknown"
    try:
        moment = datetime.datetime.fromtimestamp(since, datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return "unknown"
    return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def write_pause(pause_path, hard_pause_path, *, hard, reason):
    """Hold the loop: write one pause file, replacing the other kind.

    Returns the kind written (`"hard"` or `"soft"`). The reason is the
    file's whole content; an empty reason writes an empty file, which
    still holds and reads as the operator fallback. The pause file
    lives under the state dir, so its parents resolve through
    `paths.ensure_dir` and stay owner-only whatever the umask is.
    """
    if not isinstance(reason, str):
        raise ValueError(f"pause reason {reason!r} must be a string")
    target = hard_pause_path if hard else pause_path
    other = pause_path if hard else hard_pause_path
    directory = os.path.dirname(target)
    if directory:
        paths.ensure_dir(directory)
    paths.atomic_write_text(target, reason + "\n" if reason else "")
    try:
        os.remove(other)
    except FileNotFoundError:
        pass
    return "hard" if hard else "soft"


def clear_pauses(pause_path, hard_pause_path, freeze_path=None):
    """Drop the operator pauses; keep a pause the freeze still owns.

    Returns `{"cleared": [...], "freeze_holds": bool}`: the kinds
    removed (`"soft"`/`"hard"`, soft first) and whether a freeze
    record stands, kept or cleared. A freeze-owned pause (the record
    says the freeze wrote it and the file still carries its text)
    stays for `freeze end`; anything the operator wrote or edited
    since goes. A corrupt freeze raises instead of guessing, even
    when the operator's own pause stands beside it: `pause --status`
    may still name that pause while `resume` refuses. Recover by
    hand in that case: inspect the freeze file, and when no sweep is
    actually running, remove or repair it, then run resume again.
    """
    record = None
    if freeze_path is not None:
        record = freeze.read_freeze(freeze_path)
    cleared = []

    def owned(path):
        if record is None or not record["owned_pause"]:
            return False
        try:
            with open(path, encoding="utf-8") as handle:
                current = handle.read()
        except FileNotFoundError:
            return False
        return current in (record["pause_text"] + "\n", record["pause_text"])

    for kind, path in (("soft", pause_path), ("hard", hard_pause_path)):
        if not os.path.exists(path) or owned(path):
            continue
        os.remove(path)
        cleared.append(kind)
    return {"cleared": cleared, "freeze_holds": record is not None}
