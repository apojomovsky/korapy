"""The Limits view's sentences: what every allowance and cap means now.

Pure functions over the snapshot's own sections: provider allowance,
GitHub budget, slots and host, disk, held tickets and waiting tickets.
The browser formats and places text but holds no decision, so every
"so what" sentence and every verdict chip comes from here. A broken
or missing source section reads as no sentence (and no chip), never
as an error that would degrade the server: each card renders its own
data-problem note from its section's `{"error"}` body instead.
"""

import math

from korapy import dashboard, quota
from korapy.github import budget as github_budget

#: Tones the verdict chips may carry: the `data-status` values the
#: cards already use, never colour alone (each chip is also a word).
#: The one owner of the chip vocabulary; the view filters to it.
TONES = ("ok", "warn", "held")


def _is_error(value):
    """Whether `value` is a failed section's `{"error"}` body."""
    return isinstance(value, dict) and set(value) == {"error"}


def _number(value):
    """`value` as a finite number, else None (bools are never numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def _low_pct(low_pct):
    """The effective low line, or the registered default when unusable."""
    number = _number(low_pct)
    if number is None:
        return quota.DEFAULT_LOW_PCT
    return number


def _pct_text(low_pct):
    """The low line without a trailing `.0` when it is whole."""
    if float(low_pct).is_integer():
        return str(int(low_pct))
    return str(low_pct)


def _join_names(names):
    """`["a"]` as "a", `["a", "b"]` as "a and b", longer with commas."""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return names[0] + " and " + names[1]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _fresh_windows(info):
    """The tightest used share over a provider's windows, else None.

    A provider is fresh only while it is not stale, carries no error
    and names at least one window with a usable used share; anything
    else reads as unknown, never as a healthy zero.
    """
    if not isinstance(info, dict) or info.get("stale") or info.get("error") is not None:
        return None
    windows = info.get("windows")
    if not isinstance(windows, dict) or not windows:
        return None
    used = [
        _number(window.get("used_pct")) for window in windows.values() if isinstance(window, dict)
    ]
    used = [share for share in used if share is not None]
    if not used:
        return None
    return max(used)


def _provider_sentence(quota_view, low_pct):
    """The provider card's sentence: which pool new starts use, and the tick."""
    tick = " The tick marks the " + _pct_text(low_pct) + "% line where a provider reads low."
    if _is_error(quota_view) or not isinstance(quota_view, dict):
        return None
    providers = quota_view.get("providers")
    if not isinstance(providers, dict):
        return None
    fresh = {}
    for name in sorted(providers):
        tightest = _fresh_windows(providers[name])
        if tightest is not None:
            fresh[name] = (providers[name].get("state"), tightest)
    usable = sorted(name for name, (state, _) in fresh.items() if state in ("ok", "low"))
    if usable:
        return "New starts use " + _join_names(usable) + "." + tick
    if fresh and all(state == "exhausted" for state, _ in fresh.values()):
        return "Every fresh allowance is exhausted." + tick
    return (
        "No provider allowance is usable; the gate treats it as unknown."
        " Run `korapy quota refresh`." + tick
    )


def _recorded(bucket):
    """Whether a GitHub bucket carries a recorded reading."""
    if not isinstance(bucket, dict):
        return False
    return _number(bucket.get("remaining")) is not None or _number(bucket.get("limit")) is not None


def _github_sentence(github):
    """The budget card's sentence: pacing state in one line."""
    if _is_error(github) or not isinstance(github, dict):
        return None
    buckets = github.get("buckets")
    if not isinstance(buckets, dict):
        return None
    recorded = {name: buckets.get(name) for name in github_budget.BUCKETS}
    if not any(_recorded(bucket) for bucket in recorded.values()):
        return "No reading yet; the first GitHub call records the budget."
    pacing = github.get("pacing")
    if isinstance(pacing, dict) and pacing.get("limited") is True:
        return "The pacer is slowing calls until the reset."
    for name in github_budget.BUCKETS:
        bucket = recorded[name]
        if isinstance(bucket, dict) and _number(bucket.get("remaining")) == 0:
            label = "REST" if name == "rest" else "GraphQL"
            return "The " + label + " budget is out; calls wait for the reset."
    return "Pacing is normal."


def _slots_sentence(capacity, drive, resources):
    """The slots card's sentence: the tightest cap on new starts."""
    if _is_error(capacity) or not isinstance(capacity, dict):
        return None
    if _is_error(drive) or not isinstance(drive, dict):
        return None
    if _is_error(resources) or not isinstance(resources, dict):
        return None
    total = _number(capacity.get("total_cap"))
    live = _number(capacity.get("live"))
    remaining = _number(drive.get("starts_remaining"))
    pressure = resources.get("pressure")
    saturated = pressure.get("saturated") if isinstance(pressure, dict) else None
    if total is None or live is None or remaining is None or not isinstance(saturated, bool):
        return None
    if saturated:
        return "The host is saturated; new starts wait for the load to drop."
    if remaining <= 0:
        return "No starts left today; the day cap is reached."
    if total - live <= 0:
        return "Every agent slot is full; new starts wait for a finish."
    raw = min(total - live, remaining)
    if raw < 1:
        if remaining <= total - live:
            return "No starts left today; the day cap is reached."
        return "Every agent slot is full; new starts wait for a finish."
    room = int(raw)
    tick = " " + _RESERVED_TICK if _tick_drawable(resources) else ""
    return "Room for " + str(room) + " more agent" + ("" if room == 1 else "s") + "." + tick


_RESERVED_TICK = "The tick is the share the loop reserved for its agents."


def _reserved_share(charged, total):
    """The reserved share as a percent, or None when it draws no tick.

    The one tick resolver the slots card reads: a finite non-negative
    share over a positive total draws, anything else reads as no tick.
    """
    part = _number(charged)
    whole = _number(total)
    if part is None or whole is None or whole <= 0 or part < 0:
        return None
    return (part / whole) * 100


def _slot_ticks(resources):
    """The tick behind each slots bar, None where no bar draws one."""
    if not isinstance(resources, dict):
        return {"cpu": None, "memory": None}
    pressure = resources.get("pressure")
    charged = resources.get("charged")
    if not isinstance(pressure, dict) or not isinstance(charged, dict):
        return {"cpu": None, "memory": None}
    ncpu = _number(pressure.get("ncpu"))
    return {
        "cpu": _reserved_share(charged.get("cpu_m"), ncpu * 1000 if ncpu is not None else None),
        "memory": _reserved_share(charged.get("memory_mb"), pressure.get("mem_total_mb")),
    }


def _tick_drawable(resources):
    """Whether the CPU or memory bar carries a reserved-share tick."""
    return any(tick is not None for tick in _slot_ticks(resources).values())


def _disk_label(row):
    """The short name for one disk row, never the raw path (pure).

    Rows the snapshot builder writes carry their `label`; older or
    hand-made rows fall back to `home` for a home directory itself
    (through the one home-dir check in `dashboard`, so the two
    agree), else the final path segment, so no sentence ever
    carries a directory that names a user. A `label` that reads as
    a path (it holds a separator or matches the home-dir check) is
    rejected the same way a missing one is: it falls through to
    the path rules below, so a producer that derives `label` from
    a directory cannot reintroduce the leak server-side.
    """
    label = row.get("label")
    if isinstance(label, str) and label.strip():
        clean = label.strip()
        if "/" not in clean and "\\" not in clean and not dashboard._is_home_dir(clean):
            return clean
    path = row.get("path")
    if isinstance(path, str) and dashboard._is_home_dir(path):
        return "home"
    if isinstance(path, str):
        base = path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
        if base:
            return base
    return "disk"


def _disk_sentence(disk):
    """The disk card's sentence: the fullest disk, or the full one.

    Each disk reads by its short label (`state`, `cache`, `home`),
    never the path: a home directory names its user, so no path
    reaches the screen.
    """
    if _is_error(disk) or not isinstance(disk, dict):
        return None
    paths = disk.get("paths")
    if not isinstance(paths, list) or not paths:
        return None
    sane = []
    for row in paths:
        if not isinstance(row, dict) or "error" in row:
            return None
        path = row.get("path")
        total = _number(row.get("total"))
        used = _number(row.get("used"))
        free = _number(row.get("free"))
        if not isinstance(path, str) or total is None or total <= 0:
            return None
        if used is None or free is None or used < 0 or free < 0:
            return None
        sane.append((_disk_label(row), used, total, free))
    if not sane:
        return None
    full = [row for row in sane if row[3] == 0 or row[1] >= row[2]]
    if full:
        return "The " + max(full, key=lambda row: row[1] / row[2])[0] + " disk is full."
    fullest = max(sane, key=lambda row: row[1] / row[2])
    pct = int(math.floor(fullest[1] / fullest[2] * 100 + 0.5))
    return "The " + fullest[0] + " disk is " + str(pct) + "% full."


def _waiting_chips(drive):
    """The waiting chip: how many tickets a limit held back.

    Only entries with a string ticket count: the waiting card skips
    anything else, so the chip and the card agree on the number.
    """
    if _is_error(drive) or not isinstance(drive, dict):
        return []
    waits = drive.get("waits")
    if not isinstance(waits, list):
        return []
    count = sum(1 for row in waits if isinstance(row, dict) and isinstance(row.get("ticket"), str))
    if count == 0:
        return [{"tone": "ok", "text": "Nothing waits on a limit"}]
    if count == 1:
        return [{"tone": "warn", "text": "1 ticket waits on a limit"}]
    return [{"tone": "warn", "text": str(count) + " tickets wait on a limit"}]


def _old_data_chips(quota_view):
    """The old-data chip: how many provider readings are too old to trust."""
    if _is_error(quota_view) or not isinstance(quota_view, dict):
        return []
    providers = quota_view.get("providers")
    if not isinstance(providers, dict):
        return []
    count = sum(1 for info in providers.values() if isinstance(info, dict) and info.get("stale"))
    if count == 0:
        return []
    if count == 1:
        return [{"tone": "warn", "text": "1 reading too old to trust"}]
    return [{"tone": "warn", "text": str(count) + " readings too old to trust"}]


def _held_chips(holds):
    """The held chips: a paused or frozen loop, and held tickets.

    Only tickets with a string ref count: the held card skips anything
    else, so the chip and the card agree on the number.
    """
    if _is_error(holds) or not isinstance(holds, dict):
        return []
    chips = []
    loop = holds.get("loop")
    if isinstance(loop, dict):
        if loop.get("paused") is True:
            chips.append({"tone": "held", "text": "Loop paused"})
        if loop.get("frozen") is True:
            chips.append({"tone": "held", "text": "Loop frozen"})
    tickets = holds.get("tickets")
    if isinstance(tickets, list):
        count = sum(
            1 for row in tickets if isinstance(row, dict) and isinstance(row.get("ref"), str)
        )
        if count == 1:
            chips.append({"tone": "held", "text": "1 ticket held"})
        elif count > 1:
            chips.append({"tone": "held", "text": str(count) + " tickets held"})
    return chips


def build_section(
    *,
    quota,
    capacity,
    resources,
    drive,
    disk,
    github,
    holds,
    low_pct=quota.DEFAULT_LOW_PCT,
):
    """The `limits` snapshot section from the snapshot's own sections.

    Every input is a built snapshot section (or its `{"error"}` body,
    None, or anything else a hand-made document carries): unusable
    inputs read as no sentence and no chip, never a failure, so the
    panel never breaks the document. `low_pct` is the effective
    `quota.low_pct` setting the collector threads through; the tick
    the provider meters draw reads it back from here.
    """
    line = _low_pct(low_pct)
    ticks = _slot_ticks(resources)
    return {
        "verdict": _waiting_chips(drive) + _old_data_chips(quota) + _held_chips(holds),
        "provider": {"so_what": _provider_sentence(quota, line), "low_pct": line},
        "github": {"so_what": _github_sentence(github)},
        "slots": {
            "so_what": _slots_sentence(capacity, drive, resources),
            "cpu_tick": ticks["cpu"],
            "mem_tick": ticks["memory"],
        },
        "disk": {"so_what": _disk_sentence(disk)},
    }
