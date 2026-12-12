"""The GitHub request budget the pacer already sees, exported for the snapshot.

Not to be confused with `korapy.budget`, which derives a reviewer's
time budget from a diff: this module records GitHub API rate-limit
numbers. The `gh` seam calls `record` with the numbers it parsed out
of one answer's headers; `load` reads them back; `section` shapes the
`github` snapshot section. The file holds only budget numbers
(remaining, limit, reset per bucket plus the reading time), never a
token, login or header.
"""

import fcntl
import json
import math
import os
import time

#: The two buckets the snapshot exports, in section order.
BUCKETS = ("rest", "graphql")


def record(bucket, remaining, limit, reset, now=None, path=None):
    """Merge one bucket reading into the budget cache file (best-effort).

    `bucket` is "rest" or "graphql"; other buckets read as the other
    resource's name only through the caller's mapping, never here.
    `remaining` and `reset` are the reported numbers, `limit` the
    reported limit or None when the answer named none. The other
    bucket keeps its last reading. The read-modify-write runs under
    the same `.lock`/`flock` pattern as the pacer, so concurrent
    recorders cannot lose each other's bucket. A cache that cannot
    be written never breaks the call that already answered, so every
    failure is swallowed. Returns the recorded budget dict, or None
    when the write failed.
    """
    from korapy import paths

    if bucket not in BUCKETS:
        return None
    moment = time.time() if now is None else now
    target = path if path is not None else paths.github_budget_path()
    try:
        paths.ensure_dir(os.path.dirname(target) or ".")
        with open(target + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                current = load(path=target)
                buckets = (
                    dict(current["buckets"]) if current is not None else dict.fromkeys(BUCKETS)
                )
                buckets[bucket] = {"remaining": remaining, "limit": limit, "resets_at": reset}
                recorded = {"read_at": moment, "buckets": buckets}
                paths.atomic_write_text(target, json.dumps(recorded))
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
    except OSError:
        return None
    return recorded


def _number(value, kind):
    """`value` as `kind` (int or float), else None.

    Bools are never numbers here: a hand-crafted file carrying `true`
    where the recorder only ever writes ints reads as unknown, never
    as 1.
    """
    if isinstance(value, bool):
        return None
    if kind is int and isinstance(value, int):
        return value
    if kind is float and isinstance(value, (int, float)):
        return float(value)
    return None


def _bucket(value):
    """`value` as a budget bucket, else None (fail open, never an error)."""
    if not isinstance(value, dict):
        return None
    bucket = {
        "remaining": _number(value.get("remaining"), int),
        "limit": _number(value.get("limit"), int),
        "resets_at": _number(value.get("resets_at"), float),
    }
    return bucket


def load(path=None):
    """The last recorded budget as plain data, or None.

    None when no reading was ever recorded, and when the file is
    missing, corrupt or shaped by another hand: the cache fails open,
    so a bad file reads as "no reading yet", never as an error.
    A bucket that is missing or unusable reads as None; only numbers
    survive, so no token, login or header text can pass through.
    """
    from korapy import paths

    target = path if path is not None else paths.github_budget_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    buckets = raw.get("buckets")
    if not isinstance(buckets, dict):
        return None
    return {
        "read_at": _number(raw.get("read_at"), float),
        "buckets": {name: _bucket(buckets.get(name)) for name in BUCKETS},
    }


def bucket_levels(path=None):
    """The shared bucket's current sub-balances, fail-open, never raising.

    Returns ``{"graphql": x, "core": y}`` (points, floats) for the pass
    summary, or None for a balance the state file does not prove: no
    file yet, an unreadable or corrupt file, or an unusable value all
    read as unknown instead of breaking the pass. Reading never
    charges or waits on the bucket, like the snapshot reader; tests
    pass an injected path while production reads the default pacer
    file read-only.
    """
    from korapy.github.gh import pacing_path

    target = path if path is not None else pacing_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (FileNotFoundError, OSError, ValueError):
        return {"graphql": None, "core": None}
    if not isinstance(raw, dict):
        return {"graphql": None, "core": None}
    return {
        "graphql": _number(raw.get("graphql_tokens"), float),
        "core": _number(raw.get("core_tokens"), float),
    }


def charged_totals(path=None):
    """The bucket's cumulative charged points, read without charging.

    Returns ``{"core": x, "graphql": y}`` (points, floats) for the
    doctor's charged-vs-measured split, with an unknown half for a
    balance the state file does not prove: no file yet, an
    unreadable or corrupt file, or an unusable value all read as
    unknown instead of breaking the report. Reading never charges or
    waits on the bucket, like the snapshot reader; tests pass an
    injected path while production reads the default pacer file
    read-only.
    """
    from korapy.github.gh import pacing_path

    target = path if path is not None else pacing_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (FileNotFoundError, OSError, ValueError):
        return {"core": None, "graphql": None}
    if not isinstance(raw, dict):
        return {"core": None, "graphql": None}
    return {
        "core": _number(raw.get("charged_core"), float),
        "graphql": _number(raw.get("charged_graphql"), float),
    }


def cooldown_remaining(path=None, now=None):
    """Seconds of shared pacing cooldown left, else 0.0 (never raises).

    Reads the pacer state file directly instead of constructing the
    pacer: snapshot collection must never charge or wait on the shared
    bucket; tests pass an injected path while production reads the
    default pacer file read-only. Pacer writes land atomically, so a
    lock-free read always sees a complete file. A missing file reads
    as no cooldown;
    a corrupt one reads as the pacer's own one-backoff cooldown, so a
    truncated file never renders as ready while real `gh` calls wait.
    """
    from korapy.github.gh import GRAPHQL_COOLDOWN_S, pacing_path

    target = path if path is not None else pacing_path()
    moment = time.time() if now is None else now
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
        until = raw["cooldown_until"]
        if isinstance(until, bool):
            return 0.0
        until = float(until)
    except FileNotFoundError:
        return 0.0
    except (OSError, ValueError, KeyError, TypeError):
        return float(GRAPHQL_COOLDOWN_S)
    if not math.isfinite(until):
        return float(GRAPHQL_COOLDOWN_S)
    return max(0.0, until - moment)


def section(budget, cooldown_s):
    """The `github` snapshot section from plain data (pure).

    `budget` is `load`'s return, or None when nothing was recorded:
    both buckets then read as None ("no reading yet"). `cooldown_s`
    is the pacer's remaining cooldown in seconds; anything unusable
    reads as no cooldown. Only budget numbers leave this function.
    """
    try:
        cooldown = float(cooldown_s)
    except (TypeError, ValueError):
        cooldown = 0.0
    if not math.isfinite(cooldown) or cooldown < 0.0:
        cooldown = 0.0
    if isinstance(budget, dict):
        buckets = budget.get("buckets")
        read_at = _number(budget.get("read_at"), float)
    else:
        buckets = None
        read_at = None
    if not isinstance(buckets, dict):
        buckets = {}
    return {
        "buckets": {name: _bucket(buckets.get(name)) for name in BUCKETS},
        "read_at": read_at,
        "pacing": {"cooldown_remaining_s": cooldown, "limited": cooldown > 0.0},
    }
