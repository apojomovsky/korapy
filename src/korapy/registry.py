"""The runtime-neutral agent registry: who is running on this host.

Agents start from many places: korapy's own units, a coordinator's
subagents, another runtime, the maintainer. Any of them can ``register``,
``heartbeat`` and ``done``, so every one of them is visible, not only
the units korapy launched.

State is one JSON file per agent under ``<state>/agents/``, written
atomically under one flock, so concurrent hooks never lose a write.

Liveness is pure (``status``): a dead ``pid`` on this host is ``gone`` at
once; no heartbeat for ``registry.stale_s`` reads ``stale``, for
``registry.gone_s`` ``gone`` (dropped, and its file removed on the next
write). A ``done`` entry is ``finished`` for ``RETAIN_S``. A stale
heartbeat from a live unit that is busy running a command reads
``live``: ``status`` judges the unit's process tree (``tree``, as
``units.tree_table`` reads it) alongside the heartbeat, so an agent
blocked in a long suite never reads stalled for working. Busy means a
child younger than the heartbeat, or tree CPU time advanced since a
recent previous sample (the ``unit_cpu_s``/``unit_cpu_at`` watermark the
snapshot stamps after each read, within ``registry.stale_s``):
lifetime CPU alone never counts, and neither does a sample older than
the stale window. ``host_trees`` is the one reading of those trees: the
dashboard snapshot, the cap count, ``korapy doctor``, ``korapy agent
list`` and ``korapy why`` all pass its answer to ``visible``, so they
agree on who is live. When the unit manager cannot be read, it answers
None and the heartbeat alone decides.

A ticket is plain data (``project``, ``repo``, ``number``), never a
tracker's reference syntax. Cap accounting: a live agent on this host
holding a ticket counts toward the host's cap when
``registry.count_toward_cap`` is on; one ticket is one slot however many
agents hold it. A heartbeat or done for an agent already dropped is an
unknown id (exit 4): the agent registers again. Agents with
no ticket (reviewers, scouts, a coordinator) show but never count.
"""

import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import socket
import time

from korapy import cmdtext, paths, runtimes, settings

DIR_NAME = "agents"
LOCK_NAME = ".lock"
#: The runtimes the registry accepts: every adapter in `runtimes.NAMES`,
#: in the same order, plus the names of agents korapy never launches:
#: `codex` for foreign agents and `human` for coordinators and reviewers.
RUNTIMES = (*runtimes.NAMES, "codex", "human")
OUTCOMES = ("ok", "failed", "stopped", "timed-out")
#: A finished or gone file is deleted after this long.
RETAIN_S = 24 * 60 * 60

LIVE, STALE, FINISHED, GONE = "live", "stale", "finished", "gone"

#: Seconds after the last heartbeat within which an older descendant
#: still counts as the command the agent is blocked on: the agent
#: heartbeats, then spawns the command before its next beat.
SPAWN_GRACE_S = 120

#: CPU seconds a unit's process tree must have advanced since the
#: previous sample to count as running a command: the previous total
#: is read from the entry's own stored fields (see `prev_cpu_sample`),
#: the current total from the tree. An idle sleeper advances ~0, so a
#: wedged agent naming an old hot child no longer reads live for it.
CPU_ADVANCE_S = 1.0

#: Where an entry's ticket came from. ``explicit`` (``register``, the
#: dispatch preamble) is authoritative; ``inferred`` (a hook guessing it
#: from the worktree) fills an empty slot or corrects an older inference,
#: never an explicit ticket.
EXPLICIT, INFERRED = "explicit", "inferred"

#: Who started the agent: the dispatch loop, a coordinator, or a person's
#: untagged hand invocation. Recorded at register time from the launch's
#: `--started-by`, never inferred: entries from before the field read as
#: unknown. The launch overlay carries the same value into the unit's
#: environment, so the agent's hooks can tell a loop start from a hand
#: start without reading the registry.
STARTED_BY = ("loop", "coordinator", "hand")

#: The starter a launch records when none is named: a person's untagged
#: invocation. One fact, one place: the launch and resume verbs default
#: here, and an invalid value refuses at validation, never silently.
DEFAULT_STARTED_BY = "hand"

settings.register(
    "registry.stale_s",
    int,
    10 * 60,
    "seconds without a heartbeat before an idle agent reads stale (a live unit busy with a command reads live)",
)
settings.register(
    "registry.gone_s", int, 60 * 60, "seconds without a heartbeat before an agent is dropped"
)
settings.register(
    "registry.count_toward_cap", bool, True, "live registered ticket workers take cap slots"
)

#: Plain repository and project names: the shared `paths.REPO_NAME`
#: grammar, never a second literal.
_NAME = paths.REPO_NAME


class RegistryError(ValueError):
    """Bad input or an unknown id: the CLI maps it to exit 4."""


def config(resolved=None):
    """``{"stale_s", "gone_s", "count_toward_cap"}`` from the settings.

    Raises SettingsError when a value is out of range, non-finite, or
    gone_s is below stale_s.
    """
    resolved = resolved if resolved is not None else settings.load()
    cfg = {
        "stale_s": resolved["registry.stale_s"],
        "gone_s": resolved["registry.gone_s"],
        "count_toward_cap": resolved["registry.count_toward_cap"],
    }
    for key in ("stale_s", "gone_s"):
        if cfg[key] <= 0:
            raise settings.SettingsError(f"registry.{key} must be a positive number of seconds")
        if not math.isfinite(cfg[key]):
            raise settings.SettingsError(f"registry.{key} must be a finite number of seconds")
    if cfg["gone_s"] < cfg["stale_s"]:
        raise settings.SettingsError("registry.gone_s must not be below registry.stale_s")
    return cfg


def default_config():
    return {
        key.split(".", 1)[1]: settings.REGISTRY[key].default
        for key in settings.REGISTRY
        if key.startswith("registry.")
    }


def usable_bound(value):
    """Whether `value` is a usable seconds bound (pure).

    The one owner of the usable-bound rule: a non-bool numeric finite
    positive number of seconds. Both the watermark judge
    (`_cpu_advanced`) and the snapshot resolver
    (`snapshot._quiet_after_s`) read through this, so a bound one
    accepts can never be one the other refuses.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and value > 0


def agents_dir(path=None):
    return path or os.path.join(paths.state_dir(), DIR_NAME)


def _as_epoch(now):
    """``now`` as epoch seconds; datetimes are converted."""
    if isinstance(now, (int, float)):
        return float(now)
    return float(now.timestamp())


def _file_for(directory, agent_id):
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", agent_id)[:80].lstrip(".") or "_"
    if slug != agent_id:
        digest = hashlib.sha1(agent_id.encode()).hexdigest()[:8]
        slug = f"{slug}-{digest}"
    return os.path.join(directory, slug + ".json")


@contextlib.contextmanager
def _locked(directory):
    paths.ensure_dir(directory)
    with open(os.path.join(directory, LOCK_NAME), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            entry = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"]:
        return None
    for key in ("started_at", "last_seen", "ended_at"):
        value = entry.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
            return None
    pid = entry.get("pid")
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
        return None
    return entry


def _write(path, entry):
    paths.atomic_write_text(path, json.dumps(entry, sort_keys=True))


def _load_files(directory):
    """``[(file, entry)]`` for every readable entry, oldest start first."""
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return []
    found = []
    for name in names:
        if name.endswith(".json"):
            target = os.path.join(directory, name)
            entry = _read(target)
            if entry is not None:
                found.append((target, entry))
    found.sort(key=lambda pair: (pair[1].get("started_at") or 0, pair[1]["id"]))
    return found


def load_all(path=None):
    """Every readable entry, oldest start first. Corrupt files are skipped."""
    return [entry for _, entry in _load_files(agents_dir(path))]


def entry(agent_id, *, path=None):
    """The registry entry for `agent_id`, or None when unknown.

    The one reader the close paths use to learn a run's start: callers
    that only close never list the whole directory.
    """
    found = _read(_file_for(agents_dir(path), agent_id))
    if found is None or found.get("id") != agent_id:
        return None
    return found


def pid_alive(pid):
    """Whether ``pid`` exists on this host (EPERM means it does).

    Signal 0 only probes; nothing is sent to the process.
    """
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError, OverflowError):
        return False
    return True


def tree_cpu_total(procs):
    """The summed ``cpu_s`` over a tree's ``procs``, or None (pure).

    None when ``procs`` is unreadable (not a list): aliveness stands,
    but busyness reads unknown. A non-numeric ``cpu_s`` counts as 0,
    like before: one broken counter never hides the rest.
    """
    if not isinstance(procs, (list, tuple)):
        return None
    total = 0.0
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        cpu = proc.get("cpu_s")
        if isinstance(cpu, bool) or not isinstance(cpu, (int, float)):
            continue
        total += float(cpu)
    return total


def prev_cpu_sample(entry):
    """The previous ``(cpu_s, sampled_at)`` watermark from an entry, or None (pure).

    The one reader of the stored sample: ``status`` and the snapshot
    row both resolve the fact through this, never a second inline
    ``entry.get``. Anything unreadable reads as no sample (fail-closed,
    never busy): busyness needs proof.
    """
    if not isinstance(entry, dict):
        return None
    cpu = entry.get("unit_cpu_s")
    at = entry.get("unit_cpu_at")
    if isinstance(cpu, bool) or not isinstance(cpu, (int, float)):
        return None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    return (float(cpu), float(at))


def _cpu_advanced(total, prev, now, stale_s=None):
    """Whether ``total`` advanced ``CPU_ADVANCE_S`` past ``prev`` (pure).

    ``prev`` is a ``(cpu_s, sampled_at)`` pair as `prev_cpu_sample`
    returns; ``now`` is epoch seconds. The samples must be ordered
    (``now`` past the previous stamp): same-stamp or future-stamp reads
    read as no advance, never busy. When ``stale_s`` is given, the
    previous stamp must also be recent (``now`` minus the stamp strictly
    within the window, so a stamp exactly one window old reads as stale,
    never busy): a manager gap that leaves the watermark unstamped never
    counts old burn as fresh advance. None reads as no bound; a
    non-``None`` unusable bound reads as the registry default through
    `usable_bound` (the one owner, shared with the snapshot resolver),
    never as no bound.
    """
    if total is None or prev is None:
        return False
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return False
    try:
        prev_cpu, prev_at = prev
    except (TypeError, ValueError):
        return False
    if isinstance(prev_cpu, bool) or not isinstance(prev_cpu, (int, float)):
        return False
    if isinstance(prev_at, bool) or not isinstance(prev_at, (int, float)):
        return False
    if now <= prev_at:
        return False
    if stale_s is None:
        bound = None
    elif usable_bound(stale_s):
        bound = stale_s
    else:
        bound = default_config()["stale_s"]
    if bound is not None and now - prev_at >= bound:
        return False
    return total - prev_cpu >= CPU_ADVANCE_S


def busy_command(procs, idle_s, prev=None, now=None, stale_s=None):
    """``{"name", "age_s", "pid"}`` of the command the unit is blocked on, or None (pure).

    One resolver over the unit's process tree: a descendant counts when
    it started after the last heartbeat (its age fits in the heartbeat
    age plus ``SPAWN_GRACE_S`` for the heartbeat-then-spawn race), or
    the whole tree counts when its CPU time advanced ``CPU_ADVANCE_S``
    since ``prev`` (the previous sample as `prev_cpu_sample` returns,
    taken ``now``). When ``stale_s`` is given, the CPU sample must be
    recent (strictly within the window, so a stamp exactly one window
    old reads as stale); a non-``None`` unusable bound reads as the
    registry default through `usable_bound`, never as no bound, so one
    snapshot after a manager gap never mistakes old burn for fresh
    work. The youngest busy descendant wins; its name is the full
    command line, with environment values hidden (`cmdtext`).
    Anything unreadable reads idle (None), never busy: busyness needs
    proof. A high lifetime CPU with no advance reads idle.
    """
    if isinstance(idle_s, bool) or not isinstance(idle_s, (int, float)):
        return None
    if not isinstance(procs, (list, tuple)):
        return None
    total = tree_cpu_total(procs)
    advanced = _cpu_advanced(total, prev, now, stale_s)
    best = None
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        argv = proc.get("argv")
        if not isinstance(argv, list) or not argv:
            continue
        name = cmdtext.render([part for part in argv if isinstance(part, str) and part])
        if not name:
            continue
        age = proc.get("age_s")
        if isinstance(age, bool) or not isinstance(age, (int, float)):
            continue
        if age <= idle_s + SPAWN_GRACE_S or advanced:
            if best is None or age < best[0]:
                best = (age, {"name": name, "age_s": float(age), "pid": proc.get("pid")})
    return best[1] if best is not None else None


def status(entry, now, cfg=None, alive=pid_alive, host=None, tree=None):
    """``live`` | ``stale`` | ``finished`` | ``gone`` for one entry (pure).

    A pid is probed only when the entry was registered from this host.
    ``tree`` is the entry's unit reading from ``units.tree_table`` (None
    when unasked or unreadable): a dead unit reads ``gone``, and a live
    unit busy with a command reads ``live`` past ``stale_s``, so a long
    command never reads stalled for working. A silent, idle unit still
    reads ``stale`` past ``stale_s``, and ``gone_s`` stays terminal even
    for a busy one. Without a tree the heartbeat alone decides, exactly
    as before.
    """
    cfg = cfg or default_config()
    moment = _as_epoch(now)
    last = entry.get("last_seen") or entry.get("started_at") or 0
    if entry.get("ended_at") is not None:
        return GONE if moment - entry["ended_at"] > RETAIN_S else FINISHED
    same_host = entry.get("host") == (host or socket.gethostname())
    pid = entry.get("pid")
    if pid and same_host and not alive(pid):
        return GONE
    # One default for a malformed tree: a missing "alive" key reads
    # unasked (None), never gone and never busy, so a hand-built table
    # degrades to the heartbeat alone, exactly as without a tree.
    unit_alive = tree.get("alive") if tree is not None else None
    if same_host and unit_alive is False:
        return GONE
    age = moment - last
    if age >= cfg["gone_s"]:
        return GONE
    if age >= cfg["stale_s"]:
        if (
            tree is not None
            and same_host
            and unit_alive
            and busy_command(
                tree.get("procs"),
                age,
                prev_cpu_sample(entry),
                moment,
                cfg["stale_s"],
            )
        ):
            return LIVE
        return STALE
    return LIVE


def record_tree_cpu(entries, trees, now, path=None):
    """Store the current tree CPU totals on their entries for the next sample.

    The one writer of the ``unit_cpu_s``/``unit_cpu_at`` watermark that
    `prev_cpu_sample` reads: ``entries`` are registry entries as
    `load_all` returns, ``trees`` their ``units.tree_table`` readings,
    ``now`` epoch seconds. Only entries present in ``entries`` with a
    live, list-shaped tree are stamped; everything else is left alone.
    Returns the number stamped. Never raises: one bad file never stops
    the rest, and a snapshot that cannot stamp still reads (this sample
    judges from the previous watermark, the next from this one).
    """
    if not isinstance(entries, (list, tuple)) or not isinstance(trees, dict):
        return 0
    moment = _as_epoch(now) if isinstance(now, (int, float)) else None
    if moment is None:
        try:
            moment = _as_epoch(now.timestamp())
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 0
    stamped = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        agent_id = entry.get("id")
        if not isinstance(agent_id, str) or not agent_id:
            continue
        tree = trees.get(agent_id)
        if not isinstance(tree, dict) or not tree.get("alive"):
            continue
        total = tree_cpu_total(tree.get("procs"))
        if total is None:
            continue

        def change(found, _total=total, _moment=moment):
            found["unit_cpu_s"] = _total
            found["unit_cpu_at"] = _moment

        try:
            _update(agent_id, path, change)
        except (RegistryError, OSError, ValueError):
            continue
        else:
            stamped += 1
    return stamped


def ticket_of(entry):
    """``(repo, number)`` an entry holds, or None.

    The cap key leaves the project out: an explicit ticket names it and a
    hook's inference may not, and one ticket must stay one slot. Two
    projects on one host sharing a repository name share its slots.
    """
    ticket = entry.get("ticket")
    if not isinstance(ticket, dict) or not ticket.get("repo") or not ticket.get("number"):
        return None
    return (ticket["repo"], ticket["number"])


def make_ticket(repo=None, number=None, project=None):
    """A validated ticket dict, or None when no repo and number are given."""
    if repo in (None, "") and number in (None, ""):
        if project:
            raise RegistryError("a ticket's project needs its repo and number too")
        return None
    repo = str(repo or "")
    if not _NAME.fullmatch(repo):
        raise RegistryError(f"bad repo {repo!r}: want a plain repository name")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise RegistryError(f"bad ticket number {number!r}: want a positive integer")
    if project not in (None, "") and not _NAME.fullmatch(str(project)):
        raise RegistryError(f"bad project {project!r}: want a plain name")
    return {"project": project or "", "repo": repo, "number": number}


def _check_ticket(ticket):
    if ticket is None:
        return None
    if not isinstance(ticket, dict) or set(ticket) - {"project", "repo", "number"}:
        raise RegistryError(f"bad ticket {ticket!r}: want project, repo and number")
    checked = make_ticket(ticket.get("repo"), ticket.get("number"), ticket.get("project"))
    if checked is None:
        raise RegistryError("a ticket needs its repo and number")
    return checked


def _gc(directory, now, cfg, alive):
    # The file that was read is the one removed, never a name derived
    # from its contents: a copied or hand-edited file must not take a
    # live agent's file with it.
    for target, entry in _load_files(directory):
        if status(entry, now, cfg, alive) == GONE:
            try:
                os.unlink(target)
            except OSError:
                pass


def register(
    agent_id,
    runtime,
    *,
    ticket=None,
    model=None,
    role=None,
    profile=None,
    max_time_s=None,
    started_by=None,
    parent=None,
    pid=None,
    transcript=None,
    note=None,
    now=None,
    path=None,
    cfg=None,
    alive=pid_alive,
    host=None,
):
    """Record a live agent; idempotent (a re-register refreshes it).

    A re-register keeps the original ``started_at`` while the agent has
    not ended; after ``done`` it starts a fresh run. A ``ticket`` here is
    explicit; a re-register without one keeps the previous ticket and its
    source, so a hook retry never drops an inferred ticket. ``role`` is
    the prompt role the agent was launched with (worker, reviewer,
    triage, research or coordinator), or None; a re-register without
    one keeps the previous role.
    ``model`` is the model the agent runs (the launch's `--model`
    refinement), or None for the runtime default; a re-register without
    one keeps the previous model, so a retry never drops it.
    ``profile`` is the agent profile the launch resolved, or None; like
    the role, a re-register without one keeps the previous profile, so
    snapshot shows the recorded profile while the agent runs.
    ``max_time_s`` is the wall-clock limit in seconds the unit launched
    under, or None; a re-register without one keeps the recorded limit,
    so the close path attributes the timeout from the launch's limit,
    never from the setting at close time. ``started_by`` is who started
    the agent (one of ``STARTED_BY``: the loop, a coordinator, or a
    hand invocation), or None; a re-register without one keeps the
    recorded starter, so a retry never drops it, and entries from before
    the field simply carry none (unknown, never a guess).
    """
    if not agent_id or not agent_id.strip():
        raise RegistryError("agent id must not be empty")
    if runtime not in RUNTIMES:
        raise RegistryError(f"unknown runtime {runtime!r}: want one of {', '.join(RUNTIMES)}")
    if role is not None:
        from korapy import prompts

        if role not in prompts.ROLES:
            raise RegistryError(f"unknown role {role!r}: want one of {', '.join(prompts.ROLES)}")
    if profile is not None and (not isinstance(profile, str) or not profile):
        raise RegistryError(f"profile must be a non-empty string, not {profile!r}")
    if max_time_s is not None and (
        isinstance(max_time_s, bool) or not isinstance(max_time_s, (int, float)) or max_time_s < 1
    ):
        raise RegistryError(f"bad max_time_s {max_time_s!r}: want a positive number of seconds")
    if started_by is not None and started_by not in STARTED_BY:
        raise RegistryError(
            f"unknown started_by {started_by!r}: want one of {', '.join(STARTED_BY)}"
        )
    ticket = _check_ticket(ticket)
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid < 1):
        raise RegistryError(f"bad pid {pid!r}: want a positive integer")
    moment = _as_epoch(time.time() if now is None else now)
    directory = agents_dir(path)
    with _locked(directory):
        target = _file_for(directory, agent_id)
        old = _read(target)
        running = old is not None and old.get("ended_at") is None
        started = old["started_at"] if running and old.get("started_at") else moment
        if ticket is None and running:
            ticket = old.get("ticket")
            source = old.get("ticket_source") if ticket else None
        else:
            source = EXPLICIT if ticket else None
        if role is None and running:
            role = old.get("role")
        if model is None and running:
            model = old.get("model")
        if profile is None and running:
            profile = old.get("profile")
        if max_time_s is None and running:
            max_time_s = old.get("max_time_s")
        if started_by is None and running:
            started_by = old.get("started_by")
        unit_cpu_s = old.get("unit_cpu_s") if running else None
        unit_cpu_at = old.get("unit_cpu_at") if running else None
        entry = {
            "id": agent_id,
            "runtime": runtime,
            "ticket": ticket,
            "ticket_source": source,
            "model": model,
            "role": role,
            "profile": profile,
            "max_time_s": max_time_s,
            "started_by": started_by,
            "parent": parent,
            "pid": pid,
            "transcript": transcript,
            "host": host or socket.gethostname(),
            "started_at": started,
            "last_seen": moment,
            "note": note or "",
            "ended_at": None,
            "outcome": None,
            "pr": None,
            "unit_cpu_s": unit_cpu_s,
            "unit_cpu_at": unit_cpu_at,
        }
        _write(target, entry)
        _gc(directory, moment, cfg or default_config(), alive)
    return entry


def _update(agent_id, path, change):
    directory = agents_dir(path)
    with _locked(directory):
        target = _file_for(directory, agent_id)
        entry = _read(target)
        if entry is None or entry.get("id") != agent_id:
            raise RegistryError(f"unknown agent {agent_id!r}")
        change(entry)
        _write(target, entry)
    return entry


def heartbeat(agent_id, *, note=None, ticket=None, now=None, path=None):
    """Refresh last-seen, the activity note, and an inferred ticket.

    ``ticket`` here is a hook's guess: it fills an empty slot or corrects
    an older inference, but an explicit ``register`` ticket always wins.
    """
    moment = _as_epoch(time.time() if now is None else now)
    ticket = _check_ticket(ticket)

    def change(entry):
        if entry.get("ended_at") is not None:
            raise RegistryError(f"agent {agent_id!r} already done")
        entry["last_seen"] = moment
        if note is not None:
            entry["note"] = note
        if ticket is not None and (
            not entry.get("ticket") or entry.get("ticket_source") == INFERRED
        ):
            entry["ticket"] = ticket
            entry["ticket_source"] = INFERRED

    return _update(agent_id, path, change)


def done(agent_id, *, outcome="ok", pr=None, now=None, path=None):
    """Close the entry; it reads ``finished`` until RETAIN_S passes."""
    if outcome not in OUTCOMES:
        raise RegistryError(f"unknown outcome {outcome!r}: want one of {', '.join(OUTCOMES)}")
    moment = _as_epoch(time.time() if now is None else now)

    def change(entry):
        if entry.get("ended_at") is not None:
            raise RegistryError(f"agent {agent_id!r} already done ({entry.get('outcome')})")
        entry["last_seen"] = moment
        entry["ended_at"] = moment
        entry["outcome"] = outcome
        if pr:
            entry["pr"] = pr

    return _update(agent_id, path, change)


def default_unit_trees(entries, prefixes, host, logged=()):
    """`{unit: tree_table reading}` for the same-host unit ids in `entries`.

    `logged` are unit names a session log proves korapy started: they
    are read too, whatever prefix they carry and whether or not an
    entry names them.

    `units.tree_table` is the seam (tests inject fakes at that name):
    entries are the registry entries as `load_all` returns. An entry
    without a recorded host is never queried: the judge (`status`)
    treats a hostless entry as foreign, so querying it would only spend
    a manager read on a table the judge ignores. None when the manager
    cannot be asked, so the caller reads heartbeat-only liveness, never
    worse; {} when no entry names a unit, without touching the manager
    at all.
    """
    from korapy import units

    try:
        ids = [
            entry.get("id")
            for entry in entries or ()
            if isinstance(entry, dict) and entry.get("host") and entry.get("host") == host
        ]
        wanted = units.agent_units(ids, prefixes or ())
        return units.tree_table(sorted({*wanted, *logged}))
    except Exception:  # noqa: BLE001 - an unreadable table reads as no table
        return None


def host_trees(own_prefix=None, *, registered=None, entries=None, host=None, logged=()):
    """This host's unit trees for `visible` and `counted_tickets`, or None.

    The one liveness reading every judge of a live agent goes through,
    so the cap, the doctor, the agent list and the dashboard agree.
    Units are the ids under a registered project's prefix or
    `own_prefix` (None reads `agents.unit_prefix` as the doctor does,
    from the ops root above the working directory, else the host).
    `registered` and `entries` reuse a listing the caller already
    holds; None loads it here, and an unreadable project registry
    leaves the own prefix alone. `logged` names units a ticket's session
    logs prove it started, read whatever their prefix: a project can
    change its prefix while an agent runs. Never raises: whatever cannot
    be read answers None, and the caller falls back to the heartbeat,
    never to live and never to dead.
    """
    from korapy import projects

    try:
        if own_prefix is None:
            own_prefix = settings.load(root=settings.find_root(os.getcwd()))["agents.unit_prefix"]
        if registered is None:
            try:
                registered = projects.load_all()
            except projects.ProjectsError:
                registered = ()
        prefixes = {project.unit_prefix for project in registered} | {own_prefix}
        return default_unit_trees(
            load_all() if entries is None else entries,
            prefixes,
            host or socket.gethostname(),
            logged,
        )
    except Exception:  # noqa: BLE001 - without trees liveness reads heartbeat-only
        return None


def visible(now, cfg=None, path=None, alive=pid_alive, host=None, trees=None):
    """``[(entry, status)]`` for entries that are not gone.

    ``trees`` maps unit names to their ``units.tree_table`` readings;
    the collector resolves which ids are units (see
    ``units.agent_units``), so this only looks each entry id up. None
    reads every entry from its heartbeat alone, exactly as before.
    """
    cfg = cfg or config()
    table = trees or {}
    out = []
    for entry in load_all(path):
        state = status(entry, now, cfg, alive, host, table.get(entry.get("id")))
        if state != GONE:
            out.append((entry, state))
    return out


def counted_tickets(now=None, cfg=None, path=None, alive=pid_alive, host=None, trees=None):
    """``{(repo, number)}`` of live registered workers that count toward the cap.

    Only a live entry holding a ticket counts: stale, finished and gone
    ones free the slot, and agents without a ticket never take one. Only
    this host's entries count: the cap is a host's. ``trees`` is the
    `host_trees` reading: a unit busy past ``stale_s`` keeps its slot
    and a dead one frees it at once; None reads the heartbeat alone.
    """
    host = host or socket.gethostname()
    cfg = cfg or config()
    if not cfg["count_toward_cap"]:
        return set()
    moment = time.time() if now is None else now
    out = set()
    for entry, state in visible(moment, cfg, path, alive, host, trees):
        held = ticket_of(entry)
        if state == LIVE and held and entry.get("host") == host:
            out.add(held)
    return out
