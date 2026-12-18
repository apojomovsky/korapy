"""Merge refusal records: the stale-PR signal behind snapshot attention.

A pull request the merge gate refuses can wait for hours with nobody
told, repeating the same refusal every pass. Each refusal is recorded
in korapy state per PR and reason (`first_seen`, `last_seen` and a
count): a repeat of the same reason updates the record, a changed
reason replaces it, and a merge or close clears it. A forge timeout
is unreachable, never a refusal, so it records nothing here. The
snapshot attention band names refusals older than
`merge.refusal_max_age_s`.

Kept apart from `merge.py` so the snapshot read path stays light:
recording needs only the state dir, never the merge gate's seams.
"""

import json
import math
import os
import time

from korapy import paths, settings

#: The record file's own schema, beside any report schema: a bump here
#: changes only this file.
SCHEMA_VERSION = 1

#: The record file name inside the state dir, resolved here only.
RECORD_NAME = "merge-refusals.json"

#: Seconds a refused PR waits before snapshot attention names it: one
#: hour, so a transient refusal never pages while an hourly repeat
#: always does.
DEFAULT_MAX_AGE_S = 3600

settings.register(
    "merge.refusal_max_age_s",
    int,
    DEFAULT_MAX_AGE_S,
    "seconds a refused PR waits before snapshot attention names it",
)

#: The refusing row status: the `merge.FAIL` vocabulary, kept as a
#: literal so this module stays apart from `merge.py` (see the module
#: docstring); a test asserts the two agree.
FAIL = "fail"


def record_path(env=None):
    """The merge-refusal record: inside the state dir."""
    return os.path.join(paths.state_dir(env), RECORD_NAME)


def window_or_default(max_age_s):
    """The refusal window in seconds, or the default when unusable. Pure.

    The one normalization every refusal layer reads: the snapshot
    collector, the stale derivation and `stale` below all read the
    same window for one setting value, so a misconfigured window
    names long-refused PRs past the default instead of reading quiet
    in one layer and unknown in another.
    """
    if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)):
        return DEFAULT_MAX_AGE_S
    if not math.isfinite(max_age_s) or max_age_s <= 0:
        return DEFAULT_MAX_AGE_S
    return max_age_s


def key(repo, pr):
    """The record key for one forge PR: `owner/name#pr`. Pure."""
    return f"{repo}#{pr}"


def update(records, repo, pr, reason, now):
    """Record one refusal: a new record, an update, or a replacement. Pure.

    `records` maps keys to `{"repo", "pr", "reason", "first_seen",
    "last_seen", "count"}` dicts. A repeat of the same reason keeps
    `first_seen` and raises the count; a changed reason starts over,
    so the record always names the current refusal. Returns the
    updated mapping; the input is never mutated.
    """
    moment = float(now)
    ref = key(repo, pr)
    current = (records or {}).get(ref)
    if (
        isinstance(current, dict)
        and current.get("reason") == reason
        and isinstance(current.get("first_seen"), (int, float))
        and not isinstance(current.get("first_seen"), bool)
        and isinstance(current.get("count"), int)
        and not isinstance(current.get("count"), bool)
    ):
        entry = {
            "repo": repo,
            "pr": pr,
            "reason": reason,
            "first_seen": current["first_seen"],
            "last_seen": moment,
            "count": current["count"] + 1,
        }
    else:
        entry = {
            "repo": repo,
            "pr": pr,
            "reason": reason,
            "first_seen": moment,
            "last_seen": moment,
            "count": 1,
        }
    return {**(records or {}), ref: entry}


def reason_from_checks(checks):
    """The refusal reason for one evaluated merge: the failing rows. Pure.

    `checks` are the merge gate's rows with `name` and `status`. The
    reason joins the failing row names in gate order (`tests+checks`),
    so a repeat of the same gate failure updates one record while a
    newly failing row replaces it. Waiting (`pending`), waived and
    passing rows never name a refusal.
    """
    names = []
    for check in checks or ():
        name = getattr(check, "name", None)
        status = getattr(check, "status", None)
        if isinstance(name, str) and status == FAIL and name not in names:
            names.append(name)
    return "+".join(names)


def _usable_number(value):
    """`value` when it is a finite non-bool number, else None. Pure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def stale(records, now, max_age_s=None):
    """Refusals older than the window, as attention rows. Pure.

    Each row carries `ref`, `reason`, `age_s` (since `first_seen`)
    and `count`, sorted by ref. Malformed rows never list; an
    unreadable `now` lists nothing, never a guess.
    """
    moment = _usable_number(now)
    if moment is None:
        return []
    window = window_or_default(max_age_s)
    found = []
    for ref, entry in (records or {}).items():
        if not isinstance(entry, dict):
            continue
        reason = entry.get("reason")
        first_seen = _usable_number(entry.get("first_seen"))
        count = entry.get("count")
        if (
            not isinstance(ref, str)
            or not isinstance(reason, str)
            or not reason
            or first_seen is None
            or isinstance(count, bool)
            or not isinstance(count, int)
        ):
            continue
        age_s = moment - first_seen
        if age_s > window:
            found.append({"ref": ref, "reason": reason, "age_s": age_s, "count": count})
    found.sort(key=lambda row: row["ref"])
    return found


def load(path=None):
    """The recorded refusals, or {} when no refusal was recorded.

    The one reader of the record: a missing file reads empty; an
    unreadable or wrong-shaped file raises, and the caller turns that
    into the same `unknown` the snapshot band reads instead of
    breaking the snapshot.
    """
    target = path if path is not None else record_path()
    try:
        with open(target, encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return {}
    if not isinstance(document, dict) or not isinstance(document.get("refusals"), dict):
        raise ValueError(f"merge refusal record {target} is not a refusal record")
    return {ref: entry for ref, entry in document["refusals"].items() if isinstance(entry, dict)}


def save(records, path=None):
    """Write the refusals back, atomically. Returns the path."""
    target = path if path is not None else record_path()
    directory = os.path.dirname(target)
    if directory:
        paths.ensure_dir(directory)
    document = {"schema_version": SCHEMA_VERSION, "refusals": dict(records or {})}
    paths.atomic_write_text(target, json.dumps(document, indent=2) + "\n")
    return target


def record(repo, pr, reason, now=None):
    """Record one refusal for a PR, creating or updating its record.

    Loads, updates through `update` and saves. Returns the entry.
    Raises OSError when the state dir cannot take the record and
    ValueError when the existing record is torn; callers with an
    error stream report that, callers without one pass over it, but
    neither ever changes the merge verdict for it.
    """
    moment = time.time() if now is None else float(now)
    records = load()
    records = update(records, repo, pr, reason, moment)
    save(records)
    return records[key(repo, pr)]


def clear(repo, pr):
    """Forget one PR's refusal record (merged, closed, or replaced).

    Loads and saves only when the PR holds a record; returns True
    when a record was cleared. Raises OSError when the state dir
    cannot be read or written and ValueError when the record is torn.
    """
    records = load()
    ref = key(repo, pr)
    if ref not in records:
        return False
    del records[ref]
    save(records)
    return True
