"""The shared test lane: one of N slots per lane, queued, with proof.

`korapy lane run --name tests -- CMD` takes one of the lane's slots
and runs the command, waiting in a queue otherwise, but only when
the lane switch opts in (`LANE=1`, or `KORAPY_LANE=1` in the
environment): without it the command runs at once with one line
saying the lane was skipped. The slots are
lock files under the state dir (`<state>/lanes/<name>-<slot>.lock`),
held with a non-blocking exclusive flock and released on exit; a
dead holder's lock dies with its process, so the next waiter takes
the slot without any reaper. A wait past `lanes.wait_s` raises
`LaneTimeout` (exit 75, the existing "no free slot" code); the
command's own exit passes through unchanged. Every completed run
appends one journal row (`<state>/lanes/runs.jsonl`) the doctor's
readiness row reads.

Config lives in two settings, resolved by `resolve_lane`, the one
place that reads them: `lanes.tests` (the test-lane slot count,
default 3) and `lanes.wait_s` (one queue wait in seconds, default
1800). Other lane names queue at the default slot count.

Pure core, thin seams: `run_in_lane` takes `run` (start the command),
`flock`/`release` (take and drop one slot lock), `sleep`,
`monotonic` and `now`; the file readers and the journal writer
default to the live ones. Tests inject fakes for all of them.
"""

import contextlib
import fcntl
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from korapy import paths, settings

#: The version stamped on every journal row.
SCHEMA_VERSION = 1

#: The lane state: slot locks and the run journal live directly under it.
LANES_DIR = "lanes"

#: The journal file: one JSON row per completed run, for the readiness row.
JOURNAL_NAME = "runs.jsonl"

#: The journal lock: one file shared across slots, held while appending.
JOURNAL_LOCK_NAME = "journal.lock"

#: Slots a lane holds when nothing configures it. Three test suites fit
#: a six-core host beside the agents waiting on the model; the operator
#: raises `lanes.tests` on data from the doctor's readiness row.
DEFAULT_SLOTS = 3

#: One queue wait in seconds when nothing configures it: past this the
#: waiter leaves with 75. Thirty minutes covers a slow suite without
#: queueing forever behind a stuck holder.
DEFAULT_WAIT_S = 1800.0

#: Seconds between slot polls: one small JSON-free flock per slot, so a
#: few dozen waiters polling stay trivial.
POLL_S = 1.0

#: A day in seconds: the window the readiness row reads.
DAY_S = 24 * 3600

#: A worst queue wait past this reads as a saturated lane.
WARN_WAIT_S = 60.0

#: The environment switch that opts one run into the shared test lane.
#: The agent launch overlay exports it for every agent run, so agent
#: suites queue while a person's command runs at once. Documented in
#: `docs/configuration.md`.
LANE_VAR = "KORAPY_LANE"

#: The make variable that opts one invocation into the lane. It wins
#: over the environment, so `make check LANE=0` runs at once even on
#: an agent host.
LANE_FLAG = "LANE"

#: The raw `Environment=` text carries the lane switch: the variable
#: name bounded by whitespace or the line ends, so `KORAPY_LANE=10`
#: never reads as opted in.
LANE_ENV_RE = re.compile(r"(?:^|\s)KORAPY_LANE=1(?:\s|$)")


def use_lane(env=None) -> bool:
    """Whether this run queues on the shared test lane.

    The one resolver for the lane switch, read by `korapy lane run`
    and every lane-gated recipe: the lane is opt-in, so only the
    value `1` opts in and the default is no lane (no queue, no wait
    limit, no timeout). `LANE` wins over the environment, so `LANE=0`
    forces no lane even beside `KORAPY_LANE=1`; without `LANE`,
    `KORAPY_LANE=1` in the environment queues.
    """
    resolved = env if env is not None else os.environ
    flag = resolved.get(LANE_FLAG)
    if flag:
        return flag == "1"
    return resolved.get(LANE_VAR) == "1"


def unmarked_units(env_texts: Mapping[str, str] | None) -> list[str]:
    """Sorted units whose raw `Environment=` text lacks the lane switch.

    Pure: units launched before the overlay exported the switch (or
    outside any unit) run their suites outside the lane, and the
    doctor names them from this. A unit with no readable text reads
    as unmarked.
    """
    if not env_texts:
        return []
    return sorted(unit for unit, text in env_texts.items() if not LANE_ENV_RE.search(text or ""))


settings.register(
    "lanes.tests",
    int,
    DEFAULT_SLOTS,
    "test-lane slots: commands queued per lane lock under the state dir",
)
settings.register(
    "lanes.wait_s",
    float,
    DEFAULT_WAIT_S,
    "seconds a lane wait holds before the waiter exits 75",
)


class LaneError(Exception):
    """Usage or configuration keeps the lane from running (exit 4)."""

    exit_code = 4


class LaneTimeout(Exception):
    """The wait passed the deadline with no free slot (exit 75)."""

    exit_code = 75

    def __init__(self, waited_s):
        super().__init__(f"no free lane slot after {waited_s:.1f}s")
        self.waited_s = waited_s
        self.exit_code = 75


@dataclass(frozen=True)
class RunResult:
    """One lane run: the command's exit, the queue wait and the run time."""

    exit_code: int
    waited_s: float
    duration_s: float


@dataclass(frozen=True)
class Capacity:
    """One readiness reading: the lane day, the host load and the caps."""

    slots: int
    runs: int
    max_wait_s: float
    max_concurrent: int
    load_per_cpu: float | None
    max_load_factor: float
    total_cap: int
    live: int


def lane_dir(env=None):
    """The lane state: slot locks and the journal, resolved here only."""
    return os.path.join(paths.state_dir(env), LANES_DIR)


def slot_path(name, index, env=None):
    """One slot lock: `<state>/lanes/<name>-<index>.lock`, resolved here only.

    Each distinct lane name leaves its own lock files behind: only the
    journal trims old rows, lock files persist, so novel `--name`
    values litter the state dir.
    """
    return os.path.join(lane_dir(env), f"{name}-{index}.lock")


def journal_path(env=None):
    """The run journal: `<state>/lanes/runs.jsonl`, resolved here only."""
    return os.path.join(lane_dir(env), JOURNAL_NAME)


def journal_lock_path(env=None):
    """The journal lock: `<state>/lanes/journal.lock`, resolved here only."""
    return os.path.join(lane_dir(env), JOURNAL_LOCK_NAME)


@contextlib.contextmanager
def _journal_locked(env=None):
    """Hold the journal lock: the exclusive flock shared across slots.

    The slot locks serialize same-slot successors, but finishes on
    distinct slots hold different locks, so the journal read, trim and
    rewrite runs under this one lock instead. Blocking: the critical
    section is one small read and rewrite, and a dead holder's lock
    dies with its process.
    """
    paths.ensure_dir(lane_dir(env))
    with open(journal_lock_path(env), "a+") as handle:  # noqa: PTH123 - the lock needs a real fd
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def wait_seconds(value, where):
    """One queue wait as finite seconds of zero or more, else a LaneError.

    The one check for a lane wait, whichever source set it: the
    `lanes.wait_s` setting and the `--wait-s` flag both read through
    here, and `where` names the source in the message.
    """
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(value)
        wait_s = float(value)
        if not math.isfinite(wait_s) or wait_s < 0:
            raise ValueError(value)
    except (ValueError, OverflowError):
        raise LaneError(f"{where} {value!r} must be a number of zero or more seconds") from None
    return wait_s


def resolve_lane(name, resolved):
    """`(slots, wait_s)` for `name` from the resolved settings.

    The one place that reads `lanes.tests` and `lanes.wait_s`: the
    tests lane reads its configured count, every other name queues at
    the default. A count below one, a negative wait, or a
    non-finite wait is a LaneError naming the value.
    """
    if name == "tests":
        slots = resolved["lanes.tests"]
    else:
        slots = DEFAULT_SLOTS
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise LaneError(f"lanes.tests {slots!r} must be a whole number of one or more")
    return slots, wait_seconds(resolved["lanes.wait_s"], "lanes.wait_s")


def live_flock(path):
    """Take one slot lock without blocking: the open handle, or None.

    The handle keeps the lock until `live_release` closes it; a dead
    holder's locks die with its process, so no reaper is needed. The
    lock lives under the state dir, so its parents resolve through
    `paths.ensure_dir` and stay owner-only whatever the umask is.
    """
    paths.ensure_dir(os.path.dirname(path) or ".")
    handle = open(path, "a+b")  # noqa: PTH123 - the lock needs a real fd
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        handle.close()
        raise
    return handle


def live_release(handle):
    """Drop one slot lock: closing the handle releases the flock."""
    handle.close()


def live_run(argv, cwd):
    """Run one lane command: its exit code, passing output through."""
    proc = subprocess.run(argv, cwd=cwd)
    return proc.returncode


def _journal_recent(text, now):
    """Whether one journal line survives the append trim: recent or timeless.

    Pure: a line older than the readiness read window is dropped, and a
    line without a readable timestamp is kept, never dropped on a guess.
    """
    if now is None or not math.isfinite(now):
        return True
    try:
        parsed = json.loads(text)
        at = float(parsed.get("at"))
    except (ValueError, TypeError, AttributeError):
        return True
    if not math.isfinite(at):
        return True
    return at >= now - DAY_S


def append_journal(row, env=None):
    """Append one journal row, dropping rows older than the read window.

    Holds the journal lock shared across slots: finishes on distinct
    slots hold different slot locks, so without it the read, trim and
    rewrite race and the second write silently drops the first row.
    Only the last day feeds `day_stats`, so rows older than that are
    unread evidence: trimming them on append keeps the journal bounded
    no matter how long the host lives, and the doctor stops re-parsing
    ancient rows on every run. The lane dir lives under the state dir,
    so it is created through `paths.ensure_dir` and stays owner-only
    whatever the umask is.
    """
    with _journal_locked(env):
        path = journal_path(env)
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except OSError:
            lines = []
        try:
            now = float(row.get("at"))
        except (TypeError, ValueError, AttributeError):
            now = None
        kept = [text for text in lines if _journal_recent(text, now)]
        kept.append(json.dumps(row, sort_keys=True))
        paths.atomic_write_text(path, "".join(text + "\n" for text in kept))


def read_journal(env=None, read=None):
    """Every well-formed journal row, oldest first; [] when none yet."""
    if read is None:

        def read(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()

    try:
        text = read(journal_path(env))
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def try_slot(paths, flock):
    """`(index, handle)` for the first free slot, or None when all are held."""
    for index, path in enumerate(paths):
        handle = flock(path)
        if handle is not None:
            return index, handle
    return None


def run_in_lane(
    name,
    argv,
    *,
    cwd,
    env=None,
    slots,
    wait_s,
    run,
    flock,
    release,
    sleep,
    monotonic,
    now,
    journal=None,
):
    """Run `argv` in one of `slots` slots, waiting up to `wait_s`.

    Polls every `POLL_S`, or sooner when less of the wait is left, so
    a sub-second wait never overshoots by a whole poll.
    Takes the first free slot lock, runs the command through `run`
    (a required seam returning its exit code), appends the journal row
    while still holding the slot, then releases it. Past the deadline
    with no free slot the waiter leaves with LaneTimeout (exit 75).
    `run` is required, so a missed fake fails closed instead of running
    the suite outside the lane; `journal` defaults to the live file
    append. A journal write that fails warns on stderr and still
    returns the RunResult, so a full state dir never masks the
    command's own exit. Returns the RunResult with the command's exit
    unchanged. The live append holds the journal lock shared across
    slots, so finishes on different slots serialize their rows instead
    of racing and dropping one.
    """
    append = journal if journal is not None else (lambda row: append_journal(row, env))
    lock_paths = [slot_path(name, index, env) for index in range(slots)]
    queued_at = monotonic()
    deadline = queued_at + wait_s
    taken = try_slot(lock_paths, flock)
    while taken is None:
        moment = monotonic()
        if moment >= deadline:
            raise LaneTimeout(waited_s=moment - queued_at)
        sleep(min(POLL_S, deadline - moment))
        taken = try_slot(lock_paths, flock)
    _, handle = taken
    waited_s = monotonic() - queued_at
    start = monotonic()
    try:
        exit_code = run(list(argv), cwd)
        duration_s = monotonic() - start
        try:
            append(
                {
                    "schema_version": SCHEMA_VERSION,
                    "at": now,
                    "name": name,
                    "waited_s": waited_s,
                    "duration_s": duration_s,
                    "exit": exit_code,
                }
            )
        except OSError as err:
            print(f"korapy lane: journal append failed: {err}", file=sys.stderr)
    finally:
        release(handle)
    return RunResult(exit_code=exit_code, waited_s=waited_s, duration_s=duration_s)


def max_concurrent(rows):
    """The deepest overlap of the runs' `[at + waited_s, + duration_s)` spans."""
    spans = []
    for row in rows:
        try:
            start = float(row["at"]) + float(row.get("waited_s", 0.0))
            end = start + float(row["duration_s"])
        except (KeyError, TypeError, ValueError):
            continue
        spans.append((start, end))
    best = 0
    for start, _ in spans:
        depth = sum(1 for other, end in spans if other <= start < end)
        best = max(best, depth)
    return best


def day_stats(rows, *, now, day_s=DAY_S):
    """The last-day summary the readiness row reads: runs, waits, overlap."""
    recent = []
    for row in rows:
        try:
            at = float(row["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if now - day_s <= at <= now:
            recent.append(row)
    waits = []
    for row in recent:
        try:
            waits.append(float(row.get("waited_s", 0.0)))
        except (TypeError, ValueError):
            continue
    return {
        "runs": len(recent),
        "max_wait_s": max(waits, default=0.0),
        "max_concurrent": max_concurrent(recent),
    }


def readiness_verdict(capacity):
    """`(status, detail, fix)`: whether the host can carry more agents.

    Pure over the day stats, the current load and the caps. A hot host
    or a saturated lane warns with the numbers; anything else is ok
    with headroom named, so the cap is raised on data. Unknown load
    never blocks: a half-blind reading decides on the half it can see.
    """
    hot = capacity.load_per_cpu is not None and capacity.load_per_cpu > capacity.max_load_factor
    if hot:
        return (
            "warn",
            f"host load {capacity.load_per_cpu:.1f} per cpu above max "
            f"{capacity.max_load_factor:.1f}: new starts wait; "
            "the host cannot carry a higher agent count",
            "wait for the load to drop before raising admission.total_cap",
        )
    if capacity.runs > 0 and (
        capacity.max_concurrent >= capacity.slots or capacity.max_wait_s > WARN_WAIT_S
    ):
        return (
            "warn",
            f"test lane saturated: {capacity.max_concurrent} of {capacity.slots} "
            f"slots concurrent, worst wait {capacity.max_wait_s:.1f}s over the "
            "last day; the host cannot carry a higher agent count",
            "raise lanes.tests once the load allows, or add cores",
        )
    load = "unknown" if capacity.load_per_cpu is None else f"{capacity.load_per_cpu:.1f}"
    return (
        "ok",
        f"host can carry a higher agent count: {capacity.live} of "
        f"{capacity.total_cap} agents live, lane {capacity.max_concurrent} of "
        f"{capacity.slots} slots concurrent, worst wait "
        f"{capacity.max_wait_s:.1f}s, load {load} per cpu",
        "",
    )
