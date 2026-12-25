"""Transient systemd user units for agents: names, the spawn lock, start, stop.

One unit per ticket generation: `<prefix><repo>-<number>` for the first, and
`<prefix><repo>-<number>-r<gen>` for each later one (a resume). The prefix
comes from `agents.unit_prefix`, so several fleets can share a host. A unit
without the prefix is never listed or counted here.

Each start is appended to `units.log` in the ticket's session dir. That file
decides the next generation, and it is the proof of ownership: a live unit
is stopped only when its name is in the log, because a prefix can parse
another fleet's unit as one of ours.

Every subprocess goes through one seam. `list_units` and `start` take `run`.
`stop` takes the live units and `stop_fn`, both required, and never falls back to
the production stop (AGENTS.md, "Destructive seams have no default").

Errors map to the public exit codes: UnitExists 2, Unreachable 3, UnitsError 4.
"""

import contextlib
import fcntl
import os
import re
import subprocess
import time
from collections.abc import Mapping

from korapy import cmdtext, paths, settings

UNITS_LOG = "units.log"
SPAWN_LOCK = "spawn.lock"
LIST_TIMEOUT_S = 30
START_TIMEOUT_S = 60
STOP_TIMEOUT_S = 60

#: ACTIVE states that hold a slot. A unit still starting or stopping counts,
#: so a stopping unit cannot let the cap be exceeded for a moment.
LIVE_STATES = ("active", "activating", "deactivating", "reloading")

settings.register(
    "agents.unit_prefix", str, "korapy-agent-", "prefix of transient agent unit names"
)

#: The unit prefix and project grammar: the shared `paths.REPO_NAME`
#: pattern, never a second literal.
_PREFIX = paths.REPO_NAME
_TAIL = re.compile(
    rf"(?P<repo>{paths.REPO_NAME.pattern})-(?P<number>[1-9][0-9]*)"
    r"(?:-r(?P<gen>[1-9][0-9]*))?"
)
_WELL_FORMED = re.compile(rf"{paths.REPO_NAME.pattern}-[1-9][0-9]*(?:-r[1-9][0-9]*)?")
_GEN = re.compile(r"-r([1-9][0-9]*)$")


class UnitsError(Exception):
    """A unit could not be started or stopped, or the input is unusable (exit 4)."""

    exit_code = 4


class UnitExists(UnitsError):
    """The ticket's unit is already running: race lost or already running (exit 2)."""

    exit_code = 2


class Unreachable(UnitsError):
    """The service manager cannot be asked: fail closed, never "no units" (exit 3)."""

    exit_code = 3


def default_run(argv, timeout):
    """The production subprocess seam. A program that cannot run reads as a failure."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", cmdtext.error_text(exc))


def run_step(run, argv, timeout):
    """Run one manager step through the injectable seam, mapping a raise.

    A seam that raises instead of returning a result reads as
    `Unreachable` (exit 3), exactly like the production seam's
    returncode-127 answer: a seam raising `TimeoutExpired` must not
    escape as a traceback. Only the raise maps here; the caller grades
    the returned result. `serve`, the drive timer install and the
    heartbeat install reach this helper instead of spelling the mapping
    inline (`serve` never names `subprocess` itself, which its import
    closure forbids).
    """
    try:
        return run(argv, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        shown = cmdtext.render(argv)
        # `from None`: a chained error would print the command whole.
        raise Unreachable(f"cannot run {shown}: {cmdtext.error_text(exc)}") from None


def _check_prefix(prefix):
    if not isinstance(prefix, str) or not _PREFIX.fullmatch(prefix):
        raise UnitsError(f"unit prefix {prefix!r} must be letters, digits, '_', '.' or '-'")
    return prefix


def _check_repo(repo):
    if not paths.plain_repo_name(repo):
        raise UnitsError(f"repo name {repo!r} is not a plain repository name")


def _check_int(value, name, least):
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise UnitsError(f"{name} {value!r} must be an integer of {least} or more")
    return value


# ---------------------------------------------------------------- names


def unit_name(prefix, repo, number, gen=0):
    """`<prefix><repo>-<number>`, plus `-r<gen>` when gen > 0."""
    _check_prefix(prefix)
    _check_repo(repo)
    _check_int(number, "ticket number", 1)
    _check_int(gen, "generation", 0)
    name = f"{prefix}{repo}-{number}"
    return f"{name}-r{gen}" if gen else name


def parse_unit(prefix, name):
    """(repo, number, gen) for a unit of this prefix, else None.

    Accepts an optional `.service` suffix. It is the inverse of `unit_name`:
    the number is the last digit run before an optional `-r<gen>`, so a repo
    with hyphens or digits in its name still splits the same way.
    """
    _check_prefix(prefix)
    if not isinstance(name, str):
        return None
    if name.endswith(".service"):
        name = name[: -len(".service")]
    if not name.startswith(prefix):
        return None
    match = _TAIL.fullmatch(name[len(prefix) :])
    if not match or not paths.plain_repo_name(match.group("repo")):
        return None
    return match.group("repo"), int(match.group("number")), int(match.group("gen") or 0)


def _gen_of(unit):
    """The generation a unit name carries: its `-r<gen>` suffix, else 0."""
    match = _GEN.search(unit)
    return int(match.group(1)) if match else 0


def well_formed(name):
    """True when `name` has the shape of an agent unit name under some prefix (pure)."""
    return isinstance(name, str) and _WELL_FORMED.fullmatch(name) is not None


def names_ticket(name, repo, number):
    """True when `name` is a unit of (repo, number) under some prefix (pure).

    For a unit a session log names, whose prefix may be one no setting
    holds any more. The shape alone never proves ownership: a prefix
    can end in what reads as part of a longer repo name.
    """
    if not well_formed(name):
        return False
    tail = f"{repo}-{number}"
    stem = _GEN.sub("", name)
    return stem.endswith(tail) and stem != tail


# ---------------------------------------------------------- listing


def _parse_listed(stdout):
    """[(unit, active state, sub state)] for every unit line, any name.

    The one reader for `list-units --plain` output: `list_units` and
    `list_all` filter it differently, so a format change reads the
    same way in both. A line in an unknown shape is Unreachable,
    never "no units".
    """
    out = []
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        fields = line.split()
        if len(fields) < 4:
            raise Unreachable(f"cannot read the unit list, unexpected line: {line!r}")
        out.append((fields[0].removesuffix(".service"), fields[2], fields[3]))
    return out


def list_units(prefix, run=default_run):
    """[(unit, active state, sub state)] for this prefix's units, from the service manager.

    Raises Unreachable when the query cannot run, fails, or prints a line in a
    shape it does not know: a format change is never read as "no units".
    """
    _check_prefix(prefix)
    argv = [
        "systemctl",
        "--user",
        "list-units",
        f"{prefix}*",
        "--all",
        "--no-legend",
        "--no-pager",
        "--plain",
    ]
    try:
        proc = run(argv, timeout=LIST_TIMEOUT_S)
    except OSError as err:
        raise Unreachable(f"cannot list units: {err}") from err
    if proc.returncode != 0:
        raise Unreachable(f"cannot list units: {(proc.stderr or '').strip()}")
    return [row for row in _parse_listed(proc.stdout) if parse_unit(prefix, row[0])]


def list_all(run=default_run):
    """[(unit, active state, sub state)] for every user service unit, any launcher.

    The listing behind the worktree-holder check: another launcher's
    services never parse under our prefix, so the filtered `list_units`
    cannot see them. Only services are listed and kept: a mount like
    the root `-.mount` can never reach the batched `show`, where its
    leading dash would read as an option. Same failure shape:
    Unreachable when the query cannot run, fails, or prints an unknown
    line.
    """
    argv = [
        "systemctl",
        "--user",
        "list-units",
        "--type=service",
        "--all",
        "--no-legend",
        "--no-pager",
        "--plain",
    ]
    try:
        proc = run(argv, timeout=LIST_TIMEOUT_S)
    except OSError as err:
        raise Unreachable(f"cannot list units: {err}") from err
    if proc.returncode != 0:
        raise Unreachable(f"cannot list units: {(proc.stderr or '').strip()}")
    rows = _parse_listed(proc.stdout)
    # The raw unit token per parsed row, in order: every non-blank
    # line yields exactly one of each, so the two line up and any
    # other type drops out even when the server ignores the filter.
    tokens = [line.split()[0] for line in (proc.stdout or "").splitlines() if line.strip()]
    return [row for row, token in zip(rows, tokens) if token.endswith(".service")]


def unit_workdirs(names, run=default_run):
    """{unit: working directory} for the named units, in one batched read.

    Units with no working directory are absent. The names ride after
    `--`, so a name starting with a dash (like the root `-.mount`)
    can never read as an option. Raises Unreachable when the query
    cannot run or fails; a missing property reads as absent, never as
    an error.
    """
    names = list(names)
    if not names:
        return {}
    argv = [
        "systemctl",
        "--user",
        "show",
        "--property=Id,ActiveState,WorkingDirectory",
        "--",
        *names,
    ]
    try:
        proc = run(argv, timeout=LIST_TIMEOUT_S)
    except OSError as err:
        raise Unreachable(f"cannot read unit directories: {err}") from err
    if proc.returncode != 0:
        raise Unreachable(f"cannot read unit directories: {(proc.stderr or '').strip()}")
    found = {}
    for block in (proc.stdout or "").split("\n\n"):
        entry = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                entry[key.strip()] = value.strip()
        name = entry.get("Id", "").removesuffix(".service")
        if name and entry.get("WorkingDirectory"):
            found[name] = entry["WorkingDirectory"]
    return found


def unit_environments(names, run=default_run):
    """{unit: raw `Environment=` text} for the named units, in one batched read.

    Units the manager does not know are absent; a missing property
    reads as "". The names ride after `--`, so a name starting with
    a dash can never read as an option. Raises Unreachable when the
    query cannot run or fails. The doctor reads the lane switch off
    this text (`korapy.lane.unmarked_units`); `run` is the required
    seam, tests inject a fake.
    """
    names = list(names)
    if not names:
        return {}
    argv = [
        "systemctl",
        "--user",
        "show",
        "--property=Id,Environment",
        "--",
        *names,
    ]
    try:
        proc = run(argv, timeout=LIST_TIMEOUT_S)
    except OSError as err:
        raise Unreachable(f"cannot read unit environments: {err}") from err
    if proc.returncode != 0:
        raise Unreachable(f"cannot read unit environments: {(proc.stderr or '').strip()}")
    found = {}
    for block in (proc.stdout or "").split("\n\n"):
        entry = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                entry[key.strip()] = value.strip()
        name = entry.get("Id", "").removesuffix(".service")
        if name:
            found[name] = entry.get("Environment", "")
    return found


def agent_units(ids, prefixes):
    """`{id: unit}` for the ids that parse as a unit under one of `prefixes` (pure).

    korapy launches register under their unit name, so a korapy agent's
    registry id IS its unit; foreign ids never parse. Only the returned
    ids may be asked of `tree_table`, besides the units a session log
    proves korapy started: a unit reading never judges an id that is
    neither proven nor shaped like a unit under a known prefix.
    """
    found = {}
    for ident in ids or ():
        if not isinstance(ident, str):
            continue
        for prefix in prefixes or ():
            if parse_unit(prefix, ident) is not None:
                found[ident] = ident
                break
    return found


def _show_tree(names, run):
    """`{unit: (active state, main pid)}` for the named units.

    One batched `systemctl show` for every name. None when the manager
    cannot be asked (never "every unit dead"): the caller falls back to
    heartbeat-only liveness. The manager answers a block for every name,
    `inactive` for a unit it does not know, so a name missing here was
    not answered: the caller must not read it as dead.
    """
    argv = [
        "systemctl",
        "--user",
        "show",
        "--property=Id,ActiveState,MainPID",
        "--",
        *names,
    ]
    try:
        proc = run(argv, timeout=LIST_TIMEOUT_S)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    found = {}
    for block in (proc.stdout or "").split("\n\n"):
        entry = {}
        for line in block.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                entry[key.strip()] = value.strip()
        name = entry.get("Id", "").removesuffix(".service")
        if not name:
            continue
        try:
            main = int(entry.get("MainPID") or 0)
        except ValueError:
            main = 0
        if not entry.get("ActiveState"):
            continue
        found[name] = (entry["ActiveState"], main)
    return found


def _boot_time(read):
    """The boot epoch from `/proc/stat`, or None when unreadable."""
    try:
        text = read("/proc/stat")
    except OSError:
        return None
    if not isinstance(text, str):
        return None
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key.strip() == "btime":
            try:
                return int(value.strip())
            except ValueError:
                return None
    return None


def _stat_times(text):
    """`(utime, stime, starttime)` ticks from a `/proc/<pid>/stat` line, else None.

    The command name may hold spaces or parens, so the fields are read
    past the LAST close paren, never split from the front.
    """
    try:
        fields = text.rpartition(")")[2].split()
        return int(fields[11]), int(fields[12]), int(fields[19])
    except (IndexError, ValueError, AttributeError):
        return None


def _cmdline_argv(text):
    """The argv from a `/proc/<pid>/cmdline` read, or None when empty."""
    if not isinstance(text, str) or not text:
        return None
    argv = [part for part in text.split("\0") if part]
    return argv or None


def _descendants(main, read, listdir):
    """The pids under `main` through the per-task children files.

    Per-pid races (a process that exits mid-read) skip that branch, never
    fail the walk: fewer children read as fewer children, never as an
    error. Threads pool their children: every task dir is read.
    """
    seen = {main}
    found = []
    stack = [main]
    while stack:
        pid = stack.pop()
        try:
            tids = listdir(f"/proc/{pid}/task")
        except OSError:
            continue
        for tid in tids or ():
            try:
                text = read(f"/proc/{pid}/task/{tid}/children")
            except OSError:
                continue
            if not isinstance(text, str):
                continue
            for token in text.split():
                try:
                    child = int(token)
                except ValueError:
                    continue
                if child not in seen:
                    seen.add(child)
                    found.append(child)
                    stack.append(child)
    return found


def tree_table(names, *, now=None, run=default_run, read=None, listdir=None, clock_tick=None):
    """`{unit: {"alive", "procs"}}` for the named units' process trees.

    The one unit-tree read behind unit-aware liveness: `registry.status`
    judges a stale heartbeat against it, and the dashboard names the
    command it finds. `procs` holds one `{"pid", "age_s", "cpu_s",
    "argv"}` per descendant with a readable command line (zombies carry
    none and never name a command); only descendants list, never the
    agent itself. `procs` is None when ages are uncomputable (an
    unreadable boot time or clock tick): aliveness still stands, but
    busyness reads unknown. A unit in none of `LIVE_STATES` (one
    the manager does not know answers `inactive`) reads
    `{"alive": False, "procs": []}`: dead is data, not an error. The
    active state alone decides, as in the unit listing. A unit the
    answer leaves out, or answers without that state, is missing from the table: unread, so its heartbeat decides,
    never dead. None reads when the manager cannot be asked at all:
    every caller falls back to heartbeat-only liveness, never worse.

    `names` are unit names (the registry ids of korapy agents). No names
    means no read at all, not even a clock. `run` is the subprocess seam
    (one batched manager `show` over every name, built by `_show_tree`);
    `read`/`listdir` are the `/proc` seams, defaulting to the real
    files. `clock_tick` defaults to the host's tick; tests pin it for
    deterministic ages.
    """
    wanted = list(names or ())
    if not wanted:
        return {}
    moment = time.time() if now is None else now
    shown = _show_tree(wanted, run)
    if shown is None:
        return None
    if read is None:

        def read(path):
            with open(path, encoding="utf-8") as handle:
                return handle.read()

    if listdir is None:
        listdir = os.listdir
    if clock_tick is None:
        try:
            clock_tick = os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError):
            clock_tick = None
    tick = clock_tick if isinstance(clock_tick, int) and clock_tick > 0 else None
    states = {}
    for name in wanted:
        if name not in shown:
            continue
        active, main = shown[name]
        states[name] = (active in LIVE_STATES, main)
    boot = None
    if tick is not None and any(alive and main > 0 for alive, main in states.values()):
        boot = _boot_time(read)
    table = {}
    for name, (alive, main) in states.items():
        if not alive:
            table[name] = {"alive": False, "procs": []}
        elif main <= 0 or boot is None or tick is None:
            table[name] = {"alive": True, "procs": [] if main <= 0 else None}
        else:
            procs = []
            for child in _descendants(main, read, listdir):
                try:
                    stat = read(f"/proc/{child}/stat")
                    cmdline = read(f"/proc/{child}/cmdline")
                except OSError:
                    continue
                times = _stat_times(stat)
                argv = _cmdline_argv(cmdline)
                if times is None or argv is None:
                    continue
                utime, stime, starttime = times
                procs.append(
                    {
                        "pid": child,
                        "age_s": max(0.0, moment - (boot + starttime / tick)),
                        "cpu_s": (utime + stime) / tick,
                        "argv": argv,
                    }
                )
            table[name] = {"alive": True, "procs": procs}
    return table


def holder_of(workdir, rows):
    """The first live unit (in row order) whose working directory is `workdir`, else None.

    Pure: `rows` are `(unit, active state, working directory or None)`
    triples, and only `LIVE_STATES` count. Paths compare normalized,
    so a trailing slash never hides a holder.
    """
    want = os.path.normpath(workdir)
    for unit, active, directory in rows:
        if active not in LIVE_STATES:
            continue
        if not directory:
            continue
        if os.path.normpath(directory) == want:
            return unit
    return None


def live_holder(workdir, *, run=default_run):
    """The live unit holding `workdir` as its working directory, else None.

    The one resolver for worktree ownership: it lists every user
    service unit (any launcher, registered or not) and reads each
    live one's working directory, so a unit no registry knows still
    blocks a conflicting start. Both sides resolve symlinks before comparing,
    so a symlinked project dir never hides a holder. Raises
    Unreachable when systemd cannot be asked or answers in an unknown
    shape: a start that cannot prove the worktree free fails closed.
    A unit that dies between the listing and the read can refuse one
    start; the next attempt proceeds.
    """
    listed = list_all(run=run)
    states = {name: active for name, active, _sub in listed}
    live = [name for name, active in states.items() if active in LIVE_STATES]
    if not live:
        return None
    dirs = unit_workdirs(live, run=run)
    rows = [
        (name, states[name], os.path.realpath(directory) if directory else directory)
        for name, directory in ((name, dirs.get(name)) for name in live)
    ]
    return holder_of(os.path.realpath(workdir), rows)


def live_tickets(prefix, units):
    """{(repo, number)} for every unit in one of LIVE_STATES.

    With overlapping prefixes this can over-count, since another fleet's unit
    may parse as one of ours. Over-counting only makes admission more
    conservative, never less.
    """
    out = set()
    for name, active, _ in units:
        parsed = parse_unit(prefix, name)
        if parsed and active in LIVE_STATES:
            out.add((parsed[0], parsed[1]))
    return out


# ------------------------------------------------------------- locking


@contextlib.contextmanager
def spawn_lock():
    """One host-wide flock at `<state>/spawn.lock`. Admission and start run under it.

    Not reentrant: nesting it in the same process deadlocks.
    """
    state = paths.state_dir()
    paths.ensure_dir(state)
    with open(os.path.join(state, SPAWN_LOCK), "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# ------------------------------------------------------------ starting


#: The host-wide slice holding every project's share (MemoryMax, CPUQuota).
HOST_SLICE = "korapy.slice"

#: The controllers a budget needs. Every launch with a host budget refuses
#: when one is not delegated; see `delegated_controllers`.
REQUIRED_CONTROLLERS = ("cpu", "memory", "pids")

#: Controllers korapy sets no property for. An absent one is silently
#: skipped by `unit_argv`; it never refuses a launch.
OPTIONAL_CONTROLLERS = ("cpuset", "io")


def _limit(value, name):
    """The numeric limit, or None when unset; a bad limit is a usage error.

    None and zero read as unset: no property is set. Anything else
    must be a positive number.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UnitsError(f"{name} {value!r} must be a positive number")
    if value == 0:
        return None
    if value < 0:
        raise UnitsError(f"{name} {value!r} must be a positive number")
    return value


def _memory_assignment(value):
    return f"MemoryMax={value:g}M"


def _cpu_assignment(value):
    return f"CPUQuota={value / 10:g}%"


def _tasks_assignment(value):
    return f"TasksMax={value:g}"


def _memory_prop(value):
    return f"--property={_memory_assignment(value)}"


def _cpu_prop(value):
    return f"--property={_cpu_assignment(value)}"


def _tasks_prop(value):
    return f"--property={_tasks_assignment(value)}"


def _limit_props(memory_max, cpu_quota, tasks_max):
    """The `(controller, property)` lines for the set limits, in argv order."""
    props = []
    for value, controller, render, label in (
        (memory_max, "memory", _memory_prop, "memory_max"),
        (cpu_quota, "cpu", _cpu_prop, "cpu_quota"),
        (tasks_max, "pids", _tasks_prop, "tasks_max"),
    ):
        limit = _limit(value, label)
        if limit is not None:
            props.append((controller, render(limit)))
    return props


def _classify(tail):
    """The start-like failure bucket for a stderr tail: exists, unreachable or failed."""
    low = tail.lower()
    if "already exists" in low or "already loaded" in low:
        return "exists"
    if "failed to connect to bus" in low or "no medium found" in low:
        return "unreachable"
    return "failed"


def unit_argv(
    unit,
    workdir,
    session_dir,
    command,
    env,
    runtime_max_s,
    *,
    slice=None,
    memory_max=None,
    cpu_quota=None,
    tasks_max=None,
    controllers=None,
):
    """The `systemd-run --user` argv that starts `command` as a transient unit.

    stdout and stderr append to the session's out.log and err.log. `env` is
    `K=V` strings, or a mapping; each item becomes one `--setenv`. PATH and
    HOME are passed through explicitly. The command is a program and its
    arguments; a first element that is an option is refused.

    `slice` places the unit in a slice, and the limits cap it through the
    kernel: memory megabytes, CPU millicores (as a quota percent), and
    pids. An unset or zero limit sets no property. `controllers`, when
    given, is the delegated controller set: a limit whose controller is
    not in it is skipped, and unknown names are ignored.
    """
    _check_int(runtime_max_s, "runtime_max_s", 1)
    command = list(command)
    if not command or not isinstance(command[0], str) or command[0].startswith("-"):
        raise UnitsError(f"command {command[:1]!r} must start with a program name")
    if isinstance(env, Mapping):
        items = [f"{key}={value}" for key, value in env.items()]
    else:
        items = list(env)
    extra = []
    if slice is not None:
        if not isinstance(slice, str) or not slice:
            raise UnitsError(f"slice {slice!r} must be a non-empty slice name")
        extra.append(f"--property=Slice={slice}")
    available = None if controllers is None else set(controllers)
    for controller, prop in _limit_props(memory_max, cpu_quota, tasks_max):
        if available is not None and controller not in available:
            continue
        extra.append(prop)
    return [
        "systemd-run",
        "--user",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        f"--property=RuntimeMaxSec={runtime_max_s}",
        f"--property=StandardOutput=append:{os.path.join(session_dir, 'out.log')}",
        f"--property=StandardError=append:{os.path.join(session_dir, 'err.log')}",
        *extra,
        f"--working-directory={workdir}",
        f"--setenv=PATH={os.environ.get('PATH', '/usr/bin:/bin')}",
        f"--setenv=HOME={os.path.expanduser('~')}",
        *[f"--setenv={item}" for item in items],
        *command,
    ]


def project_slice(project):
    """`korapy-<project>.slice`: the slice holding one project's agents.

    The host slice parents it; the project's agent units run inside it.
    """
    if not isinstance(project, str) or not _PREFIX.fullmatch(project):
        raise UnitsError(f"project {project!r} cannot name a slice")
    return f"korapy-{project}.slice"


#: Root of the kernel's cgroup filesystem.
CGROUP_ROOT = "/sys/fs/cgroup"


def _check_uid(uid):
    if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
        raise UnitsError(f"uid {uid!r} must be an integer of zero or more")
    return uid


def user_service_dir(uid=None):
    """The assumed cgroup dir of the login user's manager.

    The user manager's layout is assumed, not probed: a wrong guess
    only blanks the measured columns, since missing paths read as
    unknown. The caller owns `uid`; None reads as this process's own.
    """
    if uid is None:
        uid = os.getuid()
    _check_uid(uid)
    return os.path.join(CGROUP_ROOT, "user.slice", f"user-{uid}.slice", f"user@{uid}.service")


def project_cgroup(project, uid=None):
    """The assumed cgroup dir of one project's slice, under the host slice."""
    return os.path.join(user_service_dir(uid), HOST_SLICE, project_slice(project))


def agent_cgroup(project, unit, uid=None):
    """The assumed cgroup leaf of one agent unit, under its project slice."""
    if not isinstance(unit, str) or not _WELL_FORMED.fullmatch(unit):
        raise UnitsError(f"unit name {unit!r} is not a well-formed agent unit name")
    return os.path.join(project_cgroup(project, uid), f"{unit}.service")


def controllers_path(uid=None):
    """The user slice's `cgroup.controllers` file: what the manager may enforce with.

    Built from `CGROUP_ROOT` beside `user_service_dir`, never a second
    hard-coded prefix; the uid is validated the same way, so a
    non-integer never renders into a path.
    """
    if uid is None:
        uid = os.getuid()
    _check_uid(uid)
    return os.path.join(CGROUP_ROOT, "user.slice", f"user-{uid}.slice", "cgroup.controllers")


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def read_controllers(path=None, *, read=None):
    """The controllers delegated to the user slice, as a frozenset of names.

    `read(path)` is the injected file seam; the default reads the real
    file. An unreadable file raises UnitsError: without proof of
    delegation the launch refuses rather than running unlimited.
    """
    target = path or controllers_path()
    try:
        text = read(target) if read is not None else _read_text(target)
    except OSError as err:
        raise UnitsError(f"cannot read the delegated controllers at {target}: {err}") from None
    return frozenset(text.split())


def check_controllers(available):
    """Raise UnitsError naming every required controller missing from `available`."""
    missing = [name for name in REQUIRED_CONTROLLERS if name not in set(available or ())]
    if missing:
        raise UnitsError(
            f"the user slice does not delegate {', '.join(missing)} "
            f"(see {controllers_path()}); the budget cannot be enforced"
        )


def delegated_controllers(path=None, *, read=None):
    """The delegated controllers, requiring every required one.

    Reads through `read_controllers` and refuses when a required
    controller is missing. Optional controllers simply read as absent;
    `unit_argv` skips the properties they would need.
    """
    available = read_controllers(path, read=read)
    check_controllers(available)
    return available


def _check_slice_name(name):
    if not isinstance(name, str) or not name.endswith(".slice") or name == ".slice":
        raise UnitsError(f"slice name {name!r} is not a well-formed slice unit name")
    return name


def slice_start_argv(name):
    """The `systemctl --user start` argv creating (or reusing) one slice.

    Starting an already-active slice is success. A name with dashes
    nests by itself: `korapy-web.slice` starts under `korapy.slice`
    with no extra flag.
    """
    _check_slice_name(name)
    return ["systemctl", "--user", "start", name]


def slice_set_property_argv(name, *, memory_max=None, cpu_quota=None):
    """The `systemctl --user set-property --runtime` argv for slice limits.

    None when no limit is set: assigning nothing is refused by the
    manager, so the caller skips the call. Tasks never ride on slices:
    the launch sets TasksMax on the agent unit inside the slice.
    """
    _check_slice_name(name)
    props = []
    for value, render, label in (
        (memory_max, _memory_assignment, "memory_max"),
        (cpu_quota, _cpu_assignment, "cpu_quota"),
    ):
        limit = _limit(value, label)
        if limit is not None:
            props.append(render(limit))
    if not props:
        return None
    return ["systemctl", "--user", "set-property", "--runtime", name, *props]


def ensure_slice(name, *, memory_max=None, cpu_quota=None, run):
    """Create one slice with its limits; an existing slice reads as created.

    Start is idempotent, so a slice that is already loaded is success,
    not a race. Limits apply as runtime properties, reconciled on every
    launch. Other failures map like `start`: an unreachable bus is
    Unreachable (exit 3), and anything else, manager text naming a
    refused property included, is UnitsError (exit 4). `run` is
    required: slice creation is a write seam.
    """
    start = slice_start_argv(name)
    props = slice_set_property_argv(name, memory_max=memory_max, cpu_quota=cpu_quota)
    for argv in [start, *([props] if props is not None else [])]:
        try:
            proc = run(argv, timeout=START_TIMEOUT_S)
        except OSError as err:
            raise UnitsError(f"cannot create slice {name}: {err}") from err
        if proc.returncode != 0:
            tail = ((proc.stderr or "").strip().splitlines() or ["failed"])[-1]
            bucket = _classify(tail)
            if bucket == "exists":
                continue
            if bucket == "unreachable":
                raise Unreachable(f"cannot create slice {name}: {tail}")
            raise UnitsError(f"cannot create slice {name}: {tail}")


def start(argv, session_dir, unit, run=default_run):
    """Run the start argv, then record the unit in the session's units.log.

    The argv must carry `--unit=<unit>`, and the unit must be well formed.
    "already exists" or "already loaded" (any case) raises UnitExists (exit
    2); a user manager that cannot be reached raises Unreachable (exit 3);
    any other failure raises UnitsError (exit 4).
    """
    if not isinstance(unit, str) or not _WELL_FORMED.fullmatch(unit):
        raise UnitsError(f"unit name {unit!r} is not a well-formed agent unit name")
    if f"--unit={unit}" not in argv:
        raise UnitsError(f"the start argv does not name {unit}")
    try:
        proc = run(argv, timeout=START_TIMEOUT_S)
    except OSError as err:
        raise UnitsError(f"cannot start {unit}: {err}") from err
    if proc.returncode != 0:
        tail = ((proc.stderr or "").strip().splitlines() or ["failed"])[-1]
        bucket = _classify(tail)
        if bucket == "exists":
            raise UnitExists(f"{unit}: {tail}")
        if bucket == "unreachable":
            raise Unreachable(f"cannot start {unit}: {tail}")
        raise UnitsError(f"cannot start {unit}: {tail}")
    try:
        with open(os.path.join(session_dir, UNITS_LOG), "a", encoding="utf-8") as handle:
            handle.write(unit + "\n")
    except OSError as err:
        raise UnitsError(f"{unit} started but was not recorded: {err}") from err


def started_units(session_dir):
    """The unit names recorded for this session, oldest first. Empty when none."""
    try:
        with open(os.path.join(session_dir, UNITS_LOG), encoding="utf-8") as handle:
            return [line.strip() for line in handle if line.strip()]
    except FileNotFoundError:
        return []
    except OSError as err:
        raise UnitsError(f"cannot read {UNITS_LOG}: {err}") from err


def next_gen(session_dir):
    """The generation the next start takes: 0 for the first, then one past the highest."""
    gens = [_gen_of(unit) for unit in started_units(session_dir)]
    return (max(gens) + 1) if gens else 0


# ------------------------------------------------------------ stopping


def systemctl_stop(unit):
    """The one production stop of a unit. Never call it from a test."""
    proc = default_run(["systemctl", "--user", "stop", unit], timeout=STOP_TIMEOUT_S)
    if proc.returncode != 0:
        raise UnitsError(f"cannot stop {unit}: {(proc.stderr or '').strip()}")


def unproven(prefix, repo, number, *, session_dir, list_fn):
    """Live units that parse to this ticket but are not in its units.log.

    `stop` never touches these. They are reported here so a caller can warn
    about a unit that another fleet, or a stale prefix, may own.
    """
    _check_prefix(prefix)
    _check_repo(repo)
    _check_int(number, "ticket number", 1)
    logged = set(started_units(session_dir))
    found = []
    for name, active, _ in list_fn(prefix):
        parsed = parse_unit(prefix, name)
        if not parsed or parsed[:2] != (repo, number) or active not in LIVE_STATES:
            continue
        if name not in logged:
            found.append(name)
    return found


def stop(repo, number, *, session_dir, live, stop_fn):
    """Stop every live unit of one ticket that this ticket's log proves it started.

    A unit is stopped only when its name is in `units.log` under
    `session_dir`, names (repo, number) under any prefix, and is in `live`.
    Returns the names stopped, in log order. When `stop_fn` fails partway,
    the raised error names the units already stopped.

    `live` holds the units the caller read as live and may stop;
    `stop_fn(unit)` stops one. Every argument is required, so a caller
    that forgets one fails with TypeError.
    """
    _check_repo(repo)
    _check_int(number, "ticket number", 1)
    stopped = []
    for name in dict.fromkeys(started_units(session_dir)):
        if name not in live or not names_ticket(name, repo, number):
            continue
        try:
            stop_fn(name)
        except UnitsError as err:
            done = ", ".join(stopped) or "none"
            raise type(err)(f"stopped {done}; {name} failed: {err}") from err
        stopped.append(name)
    return stopped
