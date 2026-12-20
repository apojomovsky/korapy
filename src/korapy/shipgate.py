"""The ship gate: a load-aware suite retry with a recorded give-up.

The loop's ship step runs the full local suite as its takeoff gate on
a host that runs agents at the same time. Under load the suite fails
on timing, so the gate reruns only the failed tests once before it
counts the failure, and records which tests failed. A ship that still
fails is a give-up: it is recorded per ticket branch with the failed
tests and the log path, shows in snapshot attention, and the loop
retries it past `ship.cooldown_s` once load per cpu sits below
`admission.max_load_factor` (the one load threshold, owned by
admission; this module never resolves a second one).

Pure core over plain data, thin seams at the edges: `parse_failed_ids`
reads unittest output, `rerun_argv` builds the retry, `scale_timeout`
and `smoke_timeout` bound pane waits by the measured load average,
`retry_due` is the one retry verdict, and `stale` derives the
attention rows. The record file lives under the state dir through
`record_path`, beside the merge-refusal record; the log file lives
under the cache dir through `log_path`. One writer at a time: the
ship step records a give-up once per run, so concurrent runs never
share a branch.
"""

import json
import math
import os
import time

from korapy import admission, paths, settings

#: The record file's own schema, beside any report schema: a bump here
#: changes only this file.
SCHEMA_VERSION = 1

#: The give-up record file name inside the state dir, resolved here only.
RECORD_NAME = "ship-giveups.json"

#: The directory holding one saved suite log per gave-up ship, inside
#: the cache dir, resolved here only.
LOG_DIR_NAME = "ship-logs"

#: Seconds a gave-up ship waits before the loop retries it: long enough
#: for host load to settle, short enough to page the same day.
DEFAULT_COOLDOWN_S = 1800

#: How far a pane-wait bound stretches under load: four times the base
#: at most, so a saturated host still fails loudly instead of hanging.
MAX_TIMEOUT_SCALE = 4.0

#: The load threshold is admission's: one fact, one place. This alias
#: keeps the retry verdict readable without resolving a second value.
DEFAULT_MAX_LOAD_FACTOR = admission.DEFAULT_MAX_LOAD_FACTOR

settings.register(
    "ship.cooldown_s",
    int,
    DEFAULT_COOLDOWN_S,
    "seconds a gave-up ship waits before the loop retries it",
)

settings.register(
    "ship.rerun_failed_tests",
    bool,
    True,
    "rerun only the failed tests once before counting a ship failure",
)

#: `FAIL:`/`ERROR:` unittest summary lines: `FAIL: name (a.b.C)`,
#: with an optional subtest parameter group after the parent.
_FAILED_RE = None


def _failed_pattern():
    """The compiled failed-test line pattern, built once."""
    global _FAILED_RE
    if _FAILED_RE is None:
        import re

        _FAILED_RE = re.compile(r"^(?:FAIL|ERROR): (\S+) \((\S+?)\)(?:\s+\(.*\))?\s*$")
    return _FAILED_RE


def parse_failed_ids(text):
    """The failed unittest ids in `text`, in first-seen order. Pure.

    Reads the `FAIL:`/`ERROR:` summary lines (`name (dotted.parent)`)
    and returns each as the dotted id the runner replays. Repeats list
    once; tracebacks, counts and any other shape never list, so a
    rerun replays exactly the failed tests, never a guess.
    """
    if not isinstance(text, str) or not text:
        return []
    found = []
    seen = set()
    for line in text.splitlines():
        match = _failed_pattern().match(line.strip())
        if match is None:
            continue
        name, parent = match.group(1), match.group(2)
        test_id = f"{parent}.{name}"
        if test_id not in seen:
            seen.add(test_id)
            found.append(test_id)
    return found


#: The unittest runner a rerun replays failed tests through: plain
#: `python -m unittest` takes dotted ids, while the suite's
#: `discover` form reads a positional as the start directory, so the
#: rerun never reuses the suite argv. One fact, one place: the takeoff
#: ritual builds its rerun from here, never a second copy.
RERUN_ARGV = ("python", "-m", "unittest")


def rerun_argv(failed_ids):
    """The rerun command replaying exactly `failed_ids`. Pure.

    The ids ride the plain runner (never the suite's `discover`
    form), so a lane wrap keeps its slots and the retry runs the same
    runner on the failed tests alone.
    """
    return RERUN_ARGV + tuple(failed_ids or ())


def _usable_number(value):
    """`value` when it is a finite non-bool number, else None. Pure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def scale_timeout(base_s, load1, cpus):
    """`base_s` stretched by the measured load per cpu. Pure.

    The factor is load per cpu (`load1 / cpus`), at least 1 and at most
    `MAX_TIMEOUT_SCALE`, so an idle host keeps the base bound while a
    saturated host waits longer instead of timing out on slow panes.
    Unknown load (an unreadable average or CPU count) keeps the base:
    a missing reading never shortens a wait. Unusable bases pass
    through untouched, never as a scaled guess.
    """
    base = _usable_number(base_s)
    if base is None or base <= 0:
        return base_s
    load = _usable_number(load1)
    if load is None or load < 0:
        return base
    if isinstance(cpus, bool) or not isinstance(cpus, int) or cpus <= 0:
        return base
    factor = min(MAX_TIMEOUT_SCALE, max(1.0, load / cpus))
    return base * factor


def smoke_timeout(base_s, load1_fn=None, cpus_fn=None):
    """`base_s` scaled by the live load average, or `base_s`. Live edge.

    Reads the one-minute average and the CPU count through the injected
    fns (defaulting to the real `os` readers), then scales through
    `scale_timeout`, the one scaler. An unreadable average or CPU
    count keeps the base, so a torn reading waits as before instead
    of failing the case up front.
    """
    import os as _os

    read_load = load1_fn or (lambda: _os.getloadavg()[0])
    read_cpus = cpus_fn or _os.cpu_count
    try:
        load1 = read_load()
    except (OSError, ValueError):
        return base_s
    try:
        cpus = read_cpus()
    except (OSError, ValueError):
        return base_s
    return scale_timeout(base_s, load1, cpus)


def cooldown_or_default(cooldown_s):
    """The ship cool-down in seconds, or the default when unusable. Pure.

    The one normalization every retry layer reads: the attention rows
    and the loop's retry verdict name the same window for one setting
    value, so a misconfigured window retries past the default instead
    of paging quietly in one layer and at once in another.
    """
    window = _usable_number(cooldown_s)
    if window is None or window <= 0:
        return DEFAULT_COOLDOWN_S
    return window


def rerun_enabled(env=None):
    """Whether a failed ship reruns the failed tests once. Live edge.

    Reads the resolved `ship.rerun_failed_tests` setting; any
    unreadable configuration reads enabled, so a torn config still
    retries a loaded-host failure instead of counting it at once.
    Only True enables: any other value reads disabled.
    """
    try:
        resolved = settings.load(env=env)
        return resolved["ship.rerun_failed_tests"] is True
    except Exception:
        return True


def retry_due(record, now, cooldown_s, load_per_cpu, max_load_factor):
    """Whether a gave-up ship is owed a retry. Pure.

    Due past the cool-down with load per cpu at or below the admission
    threshold. Unknown load never reads due (fail closed: an unreadable
    sensor must not launch a suite onto a saturated host), and an
    unusable record, clock, window or threshold never reads due
    either, so only a cool, calm, well-formed give-up retries.
    """
    moment = _usable_number(now)
    if moment is None or not isinstance(record, dict):
        return False
    first_seen = _usable_number(record.get("first_seen"))
    if first_seen is None:
        return False
    load = _usable_number(load_per_cpu)
    if load is None or load < 0:
        return False
    threshold = _usable_number(max_load_factor)
    if threshold is None or threshold <= 0:
        return False
    window = cooldown_or_default(cooldown_s)
    return moment - first_seen >= window and load <= threshold


def key(branch):
    """The record key for one ship branch: the branch itself. Pure."""
    return branch


def update(records, branch, ticket, failed_tests, log, now):
    """Record one gave-up ship: a new record, an update, or a reset. Pure.

    A repeat of the same failed set keeps `first_seen` and raises the
    count; a changed set starts over, so the record always names the
    current failure. Returns the updated mapping; the input is never
    mutated.
    """
    moment = float(now)
    failed = list(failed_tests or [])
    ref = key(branch)
    current = (records or {}).get(ref)
    if (
        isinstance(current, dict)
        and current.get("failed_tests") == failed
        and isinstance(current.get("first_seen"), (int, float))
        and not isinstance(current.get("first_seen"), bool)
        and isinstance(current.get("count"), int)
        and not isinstance(current.get("count"), bool)
    ):
        entry = {
            "branch": branch,
            "ticket": ticket,
            "failed_tests": failed,
            "log": log,
            "first_seen": current["first_seen"],
            "last_seen": moment,
            "count": current["count"] + 1,
        }
    else:
        entry = {
            "branch": branch,
            "ticket": ticket,
            "failed_tests": failed,
            "log": log,
            "first_seen": moment,
            "last_seen": moment,
            "count": 1,
        }
    return {**(records or {}), ref: entry}


def _usable_record(ref, entry):
    """`entry` as an attention row's source, or None when malformed. Pure."""
    if not isinstance(ref, str) or not ref:
        return None
    if not isinstance(entry, dict):
        return None
    branch = entry.get("branch")
    ticket = entry.get("ticket")
    failed = entry.get("failed_tests")
    log = entry.get("log")
    first_seen = _usable_number(entry.get("first_seen"))
    count = entry.get("count")
    if (
        branch != ref
        or not (ticket is None or (isinstance(ticket, int) and not isinstance(ticket, bool)))
        or not isinstance(failed, list)
        or not all(isinstance(name, str) for name in failed)
        or not isinstance(log, str)
        or not log
        or first_seen is None
        or isinstance(count, bool)
        or not isinstance(count, int)
    ):
        return None
    return entry


def stale(records, now, cooldown_s, load_per_cpu, max_load_factor):
    """Gave-up ships as attention rows, each with its retry verdict. Pure.

    Each row carries `ref` (the ticket branch), `ticket`, `branch`,
    `failed_tests`, `log`, `age_s` (since `first_seen`), `count` and
    `retry_due` (through `retry_due`, None when load is unknown so the
    band shows the give-up while the loop still waits). Malformed rows
    never list; an unreadable `now` lists nothing, never a guess.
    """
    moment = _usable_number(now)
    if moment is None:
        return []
    window = cooldown_or_default(cooldown_s)
    load = _usable_number(load_per_cpu)
    threshold = _usable_number(max_load_factor)
    found = []
    for ref, entry in (records or {}).items():
        usable = _usable_record(ref, entry)
        if usable is None:
            continue
        age_s = moment - usable["first_seen"]
        if age_s < 0:
            continue
        if load is None or threshold is None or threshold <= 0:
            due = None
        else:
            # The one retry verdict: `retry_due` owns the
            # cool-down-plus-load rule, so the band and any loop
            # reading it grade the same give-up the same way.
            due = retry_due(usable, moment, window, load, threshold)
        found.append(
            {
                "ref": ref,
                "ticket": usable["ticket"],
                "branch": usable["branch"],
                "failed_tests": list(usable["failed_tests"]),
                "log": usable["log"],
                "age_s": age_s,
                "count": usable["count"],
                "retry_due": due,
            }
        )
    found.sort(key=lambda row: str(row["ref"]))
    return found


def prune(records, now, max_age_s=None):
    """Drop records no ship step refreshes anymore. Pure.

    Entries whose newest usable stamp is older than `max_age_s`
    (default one week) go, as do entries with no usable stamp: a
    deleted branch stops paging even before the next green ship
    clears it. Returns the pruned mapping; the input is never mutated.
    """
    moment = _usable_number(now)
    if moment is None:
        return dict(records or {})
    bound = _usable_number(max_age_s)
    if bound is None or bound <= 0:
        bound = 7 * 24 * 3600
    kept = {}
    for ref, entry in (records or {}).items():
        if not isinstance(entry, dict):
            continue
        stamps = [
            stamp
            for stamp in (
                _usable_number(entry.get("first_seen")),
                _usable_number(entry.get("last_seen")),
            )
            if stamp is not None
        ]
        if not stamps or moment - max(stamps) > bound:
            continue
        kept[ref] = entry
    return kept


def record_path(env=None):
    """The ship give-up record: inside the state dir."""
    return os.path.join(paths.state_dir(env), RECORD_NAME)


def log_path(name, env=None):
    """The saved suite log for one give-up: inside the cache dir."""
    import re as _re

    safe = _re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "unknown")
    return os.path.join(paths.cache_dir(env), LOG_DIR_NAME, f"{safe}.log")


def load(path=None, env=None):
    """The recorded give-ups, or {} when none was recorded.

    The one reader of the record: a missing file reads empty; an
    unreadable or wrong-shaped file raises, and the caller turns that
    into the same `unknown` the snapshot band reads instead of
    breaking the snapshot. An unrecognized `schema_version` raises
    too, so a newer record is never misread as this version's shape;
    a missing version reads as this version, the only one that ever
    wrote without one.
    """
    target = path if path is not None else record_path(env)
    try:
        with open(target, encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(document, dict) or not isinstance(document.get("giveups"), dict):
        raise ValueError(f"ship record {target} is not a ship record")
    version = document.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ValueError(
            f"ship record {target} has schema version {version!r}, want {SCHEMA_VERSION}"
        )
    return {ref: entry for ref, entry in document["giveups"].items() if isinstance(entry, dict)}


def save(records, path=None, env=None):
    """Write the give-ups back, atomically. Returns the path."""
    target = path if path is not None else record_path(env)
    directory = os.path.dirname(target)
    if directory:
        paths.ensure_dir(directory)
    document = {"schema_version": SCHEMA_VERSION, "giveups": dict(records or {})}
    paths.atomic_write_text(target, json.dumps(document, indent=2) + "\n")
    return target


def save_log(name, text, path=None, env=None):
    """Save one failed suite log, atomically. Returns the path."""
    target = path if path is not None else log_path(name, env)
    directory = os.path.dirname(target)
    if directory:
        paths.ensure_dir(directory)
    paths.atomic_write_text(target, text if isinstance(text, str) else "")
    return target


def record(branch, ticket, failed_tests, log, now=None, env=None):
    """Record one gave-up ship for a branch, creating or updating it.

    Loads, prunes records no ship step refreshes anymore, updates
    through `update` and saves. Returns the entry. Pruning reads the
    default bound, beside the retry window the rows page on, so a
    wide retry window never drops rows the snapshot still pages.
    Raises OSError when the state dir cannot take the record and
    ValueError when the existing record is torn; callers with an
    error stream report that, callers without one pass over it, but
    neither ever changes the ship verdict for it. One writer at a
    time (see the module docstring): the atomic write survives a
    crash mid-save, but concurrent writers could still lose an
    increment.
    """
    moment = time.time() if now is None else float(now)
    records = load(env=env)
    records = prune(records, moment)
    records = update(records, branch, ticket, failed_tests, log, moment)
    save(records, env=env)
    return records[key(branch)]


def clear(branch, path=None, env=None):
    """Forget one branch's give-up record (a later ship went green).

    Loads and saves only when the branch holds a record; returns True
    when a record was cleared. Raises OSError when the state dir
    cannot be read or written and ValueError when the record is torn.
    One writer at a time, like `record`.
    """
    records = load(path, env=env)
    ref = key(branch)
    if ref not in records:
        return False
    del records[ref]
    save(records, path, env=env)
    return True
