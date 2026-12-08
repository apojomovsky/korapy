"""The host's project registry: which projects share this host.

Each project registers one file, ``projects.d/<name>.toml`` in the korapy
config dir, naming its unit prefix, its ops root, and its share of the
host: a guaranteed floor and a ceiling. An optional ``eligibility``
entry names the policy module the dispatch pass asks for startable
tickets. Launch admission reads the registry, so one project's agents
count against the host total no matter which project starts them.
"""

import math
import os
import re
import tomllib
from typing import NamedTuple

from korapy import admission, eligibility, paths, settings

#: The registry directory, inside the korapy config dir.
PROJECTS_DIR = "projects.d"

#: Plain project and repository names: the shared `paths.REPO_NAME`
#: grammar, never a second literal.
_NAME = paths.REPO_NAME


class ProjectsError(ValueError):
    """A registration file is unusable (exit 4, configuration error)."""

    exit_code = 4


class Project(NamedTuple):
    """One registered project: its name, unit prefix, ops root and share.

    `eligibility` is the optional policy entry point (`module:function`
    or `path/to/policy.py:function`) the dispatch pass calls; None
    registers no candidates. `resources` is the normalized `[resources]`
    share table (weight, per-dimension floors and ceilings), or None when
    the file sets none; the budget gate reads it, never the file.
    """

    name: str
    unit_prefix: str
    root: str
    floor: int = 0
    ceiling: int | None = None
    eligibility: str | None = None
    resources: dict | None = None


def projects_dir(config_dir: str | None = None) -> str:
    """The registry directory: `projects.d` in the korapy config dir."""
    return os.path.join(config_dir or paths.config_dir(), PROJECTS_DIR)


def _fail(path: str, text: str) -> ProjectsError:
    return ProjectsError(f"{path}: {text}")


def terminated(prefix: str) -> str:
    """`prefix` with the trailing separator every load normalizes to.

    The separator is part of the prefix: unit names read
    `<prefix><repo>-<number>`, as with the default `korapy-agent-`.
    """
    return prefix if prefix.endswith("-") else prefix + "-"


def _plain(value: object) -> bool:
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _count(value: object, what: str, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(path, f"{what} must be an integer")
    if value < 0:
        raise _fail(path, f"{what} {value} must be zero or more")
    return value


#: The top-level keys a registration file may hold: exactly the ones
#: ``_project`` reads below. Strict: any other key is an error naming the
#: file and the key, never a silent default (a misspelled share header
#: would otherwise load with no share).
_PROJECT_KEYS = frozenset(
    ("name", "unit_prefix", "root", "floor", "ceiling", "eligibility", "resources")
)

#: The keys a ``[resources]`` share table may hold: the remainder weight,
#: per-dimension floors, and optional per-dimension ceilings. Strict: any
#: other key is an error, never silently dropped.
_RESOURCE_KEYS = (
    "weight",
    "cpu_floor_m",
    "memory_floor_mb",
    "pids_floor",
    "cpu_ceiling_m",
    "memory_ceiling_mb",
    "pids_ceiling",
)

#: The share-table key holding each dimension's floor and ceiling.
_RESOURCE_FLOORS = {
    "cpu_m": "cpu_floor_m",
    "memory_mb": "memory_floor_mb",
    "pids": "pids_floor",
}
_RESOURCE_CEILINGS = {
    "cpu_m": "cpu_ceiling_m",
    "memory_mb": "memory_ceiling_mb",
    "pids": "pids_ceiling",
}


def _share_weight(value: object, path: str):
    """The remainder weight: a number of zero or more (floor only at zero)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail(path, "[resources] weight must be a number")
    if not math.isfinite(value) or value < 0:
        raise _fail(path, f"[resources] weight {value!r} must be zero or more")
    return value


def _share_table(raw: object, path: str) -> dict | None:
    """The normalized ``[resources]`` share table, or None when absent.

    Missing floors read as zero, a missing weight as one, missing ceilings
    as no cap: the same defaults the budget core applies. Unknown keys, bad
    types, and a floor above its ceiling are errors naming the file.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _fail(path, "[resources] must be a table")
    if not raw:
        raise _fail(path, "[resources] is an empty table")
    for key in raw:
        if key not in _RESOURCE_KEYS:
            raise _fail(path, f"[resources] has no key {key!r}")
    weight = _share_weight(raw.get("weight", 1), path)
    share: dict = {"weight": weight}
    for dim in ("cpu_m", "memory_mb", "pids"):
        floor = _count(
            raw.get(_RESOURCE_FLOORS[dim], 0), f"[resources] {_RESOURCE_FLOORS[dim]}", path
        )
        ceiling = raw.get(_RESOURCE_CEILINGS[dim])
        if ceiling is not None:
            ceiling = _count(ceiling, f"[resources] {_RESOURCE_CEILINGS[dim]}", path)
        if ceiling is not None and floor > ceiling:
            raise _fail(
                path,
                f"[resources] {dim} floor {floor} is above its ceiling {ceiling}",
            )
        share[_RESOURCE_FLOORS[dim]] = floor
        share[_RESOURCE_CEILINGS[dim]] = ceiling
    return share


def _project(stem: str, path: str, raw: object) -> Project:
    if not isinstance(raw, dict):
        raise _fail(path, "the file must hold a TOML table")
    for key in raw:
        if key not in _PROJECT_KEYS:
            raise _fail(
                path,
                f"unknown key {key!r}: expected one of {', '.join(sorted(_PROJECT_KEYS))}",
            )
    name = raw.get("name")
    if name != stem or not _plain(name):
        raise _fail(path, f"name {name!r} must equal the file stem {stem!r}")
    prefix = raw.get("unit_prefix")
    if not isinstance(prefix, str) or not prefix:
        raise _fail(path, "unit_prefix must be a non-empty string")
    prefix = terminated(prefix)
    root = raw.get("root")
    if not isinstance(root, str) or not os.path.isabs(root):
        raise _fail(path, f"root {root!r} must be an absolute path")
    floor = _count(raw.get("floor", 0), "floor", path)
    ceiling = raw.get("ceiling")
    if ceiling is not None:
        ceiling = _count(ceiling, "ceiling", path)
    if ceiling is not None and floor > ceiling:
        raise _fail(path, f"floor {floor} is above its ceiling {ceiling}")
    entry = raw.get("eligibility")
    if entry is not None:
        if not isinstance(entry, str) or not entry or ":" not in entry:
            raise _fail(
                path,
                f"eligibility {entry!r} must look like "
                "module:function or path/to/policy.py:function",
            )
    return Project(
        name=name,
        unit_prefix=prefix,
        root=os.path.normpath(root),
        floor=floor,
        ceiling=ceiling,
        eligibility=entry,
        resources=_share_table(raw.get("resources"), path),
    )


def load_all(config_dir: str | None = None) -> list[Project]:
    """Every registered project, sorted by name.

    A missing registry dir is an empty list. A bad file is a
    ProjectsError naming the file, never a silent skip.
    """
    directory = projects_dir(config_dir)
    try:
        names = sorted(os.listdir(directory))
    except FileNotFoundError:
        return []
    except OSError as err:
        raise ProjectsError(f"{directory}: cannot list the registry: {err}") from None
    found = []
    seen: dict[str, str] = {}
    for name in names:
        if not name.endswith(".toml"):
            continue
        path = os.path.join(directory, name)
        try:
            with open(path, "rb") as handle:
                raw = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as err:
            raise ProjectsError(f"{path}: cannot read the registration: {err}") from None
        project = _project(os.path.splitext(name)[0], path, raw)
        if project.unit_prefix in seen:
            raise _fail(
                path,
                f"unit_prefix {project.unit_prefix!r} is already "
                f"registered by project {seen[project.unit_prefix]!r}",
            )
        seen[project.unit_prefix] = project.name
        found.append(project)
    return sorted(found, key=lambda project: project.name)


def _weight_of(table: dict) -> float:
    """The `[resources]` weight a share table carries, defaulting to one."""
    return table.get("weight", 1)


def weight_of(project: Project) -> float:
    """The project's `[resources]` weight for every share division. Pure.

    The one resolver for the weight: the fleet share, the dashboard
    panel and the pass's read allowance all read through here, so one
    project's weight never means two things in one pass.
    """
    return _weight_of(dict(project.resources or {}))


def _percent(part: float, whole: float) -> float | None:
    """`part` of `whole` as a percentage, None when the whole is zero."""
    if whole <= 0:
        return None
    return part / whole * 100


def _project_variants(root: str) -> list[str]:
    """One root's resolved entry variants, skipping unreadable entries.

    Names come from `settings.repo_names` and each variant from
    `settings.load`, the one layered resolution, so the modes never
    disagree with the passes. One bad entry hides that entry's vote,
    never the project: the pass still refuses a broken file loudly.
    """
    variants = []
    for name in settings.repo_names(root):
        try:
            variants.append(settings.load(root=root, repo=name)["tracker.variant"])
        except Exception:  # noqa: BLE001 - one bad entry hides the mode, never the lane
            continue
    return variants


def project_modes(registered, *, variants_of=None) -> dict:
    """`{project name: tracker mode}` for the snapshot's `projects` section.

    Pure over `registered` plus the `variants_of(root)` seam (None
    reads through `_project_variants`). One board entry puts the
    project in board mode, since board semantics are then in play for
    the lane; all labels reads "labels"; no readable entry reads None,
    so the lane shows counts with no mode word. An unreadable project
    reads None too, never an error: the section stays readable while
    the passes still refuse the broken file.
    """
    resolve = variants_of if variants_of is not None else _project_variants
    modes = {}
    for project in registered or ():
        try:
            variants = [v for v in resolve(project.root) if v in ("labels", "board")]
        except Exception:  # noqa: BLE001 - one bad project hides its mode, never the section
            variants = []
        if "board" in variants:
            modes[project.name] = "board"
        elif variants:
            modes[project.name] = "labels"
        else:
            modes[project.name] = None
    return modes


def share_rows(found: list[Project], *, total_cap: int) -> list[dict]:
    """Each project's fleet share as percentages, sorted by name (pure).

    `configured` is the project's `[resources]` weight as a share of
    all registered weights; `effective` is the same share after
    `budget_shares` zeroes the projects that can start no agent (a
    ceiling of 0, or a host total of 0), the share each project would
    actually contend for right now. Either reads None when its whole
    is zero. Neither touches the disk, the clock or the ledger: the
    `projects` verb and the dashboard panel both read this one
    resolver.
    """
    configured_total = math.fsum(weight_of(project) for project in found)
    live = budget_shares(found, total_cap=total_cap)
    effective_total = math.fsum(_weight_of(table) for table in live.values())
    rows = []
    for project in sorted(found, key=lambda project: project.name):
        weight = weight_of(project)
        rows.append(
            {
                "name": project.name,
                "weight": weight,
                "configured": _percent(weight, configured_total),
                "effective": _percent(_weight_of(live[project.name]), effective_total),
                "ceiling": project.ceiling,
            }
        )
    return rows


def format_share(value: float | None) -> str:
    """A share percentage for the terminal: `80%`, `33.3%` or `unknown`."""
    if value is None:
        return "unknown"
    if value == int(value):
        return f"{int(value)}%"
    return f"{value:.1f}%"


_INT_RE = re.compile(r"[+-]?\d+")


def parse_share(text: str, where: str) -> int | float:
    """A `NAME=VALUE` share amount: an int for an integer spelling, else a float.

    Anything else (an empty, non-numeric, non-finite or negative
    value) is a ProjectsError naming `where`, so the verb reports it
    as a usage error (exit 4).
    """
    try:
        number: int | float = int(text) if _INT_RE.fullmatch(text) else float(text)
    except ValueError:
        raise _fail(where, f"share {text!r} must be a number of zero or more") from None
    if isinstance(number, bool) or not math.isfinite(number) or number < 0:
        raise _fail(where, f"share {text!r} must be a number of zero or more")
    return number


def _registration_text(project: Project) -> str:
    """The canonical text of one registration file.

    The one writer behind `set_weights`: every setting the strict
    reader accepts round-trips (name, prefix, root, floor, ceiling,
    eligibility and the `[resources]` share table with its nonzero
    floors and set ceilings), so a share change rewrites the file
    without dropping a setting. Hand-written comments do not
    round-trip; settings always do.
    """
    lines = [
        f"name = {settings.toml_scalar(project.name)}",
        f"unit_prefix = {settings.toml_scalar(project.unit_prefix)}",
        f"root = {settings.toml_scalar(project.root)}",
        f"floor = {project.floor}",
    ]
    if project.ceiling is not None:
        lines.append(f"ceiling = {project.ceiling}")
    if project.eligibility is not None:
        lines.append(f"eligibility = {settings.toml_scalar(project.eligibility)}")
    table = project.resources or {}
    if table:
        lines.append("")
        lines.append("[resources]")
        lines.append(f"weight = {table.get('weight', 1)!r}")
        for key in ("cpu_floor_m", "memory_floor_mb", "pids_floor"):
            if table.get(key, 0):
                lines.append(f"{key} = {table[key]}")
        for key in ("cpu_ceiling_m", "memory_ceiling_mb", "pids_ceiling"):
            if table.get(key) is not None:
                lines.append(f"{key} = {table[key]}")
    return "\n".join(lines) + "\n"


def set_weights(changes: dict[str, int | float], config_dir: str | None = None) -> list[dict]:
    """Set registration weights from share numbers, and report old and new shares.

    Values are percentages summing to 100, or any positive numbers
    normalised to 100; every registered project must be named, so one
    set always leaves the fleet summing to 100. The write goes through
    this registry module (the one resolver for registrations): each
    named file is rewritten by `_registration_text` and read back, so a
    failed write surfaces here. Unknown or missing names, an empty
    change, a bad number and a change leaving every project at zero
    are a ProjectsError (exit 4), and a refused change writes nothing.
    Returns one `{name, old, new}` row per changed project with the
    configured shares before and after, sorted by name.

    Every text is staged and every target checked writable before the
    first write, so a refusal writes nothing; once writes start they run
    file by file, so an I/O failure names the failed file and may leave
    earlier files rewritten, and a concurrent edit in the same window is
    last-writer-wins. Re-running the same set converges: each weight is
    a pure function of the inputs.
    """
    found = load_all(config_dir)
    if not changes:
        raise ProjectsError("no shares to set: name at least one project as NAME=VALUE")
    names = {project.name for project in found}
    for name in sorted(changes):
        if name not in names:
            want = ", ".join(sorted(names)) or "no registered project"
            raise ProjectsError(f"unknown project {name!r}: expected one of {want}")
    missing = sorted(names - set(changes))
    if missing:
        raise ProjectsError(
            "share must name every registered project: "
            f"missing {', '.join(missing)} (want NAME=VALUE for each)"
        )
    for name, value in changes.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ProjectsError(f"share for {name} must be a number of zero or more")
    total = math.fsum(float(value) for value in changes.values())
    if total <= 0:
        raise ProjectsError("refusing a share set that leaves every project at zero")
    if math.isclose(total, 100.0, rel_tol=1e-9, abs_tol=1e-9):
        weights = dict(changes)
    else:
        weights = {name: value / total * 100 for name, value in changes.items()}
    old_rows = {row["name"]: row for row in share_rows(found, total_cap=total_cap())}
    directory = projects_dir(config_dir)
    staged = []
    for name in sorted(weights):
        (project,) = [entry for entry in found if entry.name == name]
        table = dict(project.resources or {})
        table["weight"] = weights[name]
        updated = Project(
            name=project.name,
            unit_prefix=project.unit_prefix,
            root=project.root,
            floor=project.floor,
            ceiling=project.ceiling,
            eligibility=project.eligibility,
            resources=table,
        )
        staged.append((os.path.join(directory, f"{name}.toml"), _registration_text(updated)))
    for path, _text in staged:
        _check_writable(path)
    for path, text in staged:
        try:
            paths.atomic_write_text(path, text)
        except OSError as err:
            raise ProjectsError(f"{path}: cannot write the registration: {err}") from None
    reread = {entry.name: entry for entry in load_all(config_dir)}
    for name, weight in weights.items():
        table = reread[name].resources
        if table is None or table.get("weight") != weight:
            raise ProjectsError(f"{name}: the share write did not round-trip")
    new_rows = {
        row["name"]: row for row in share_rows(list(reread.values()), total_cap=total_cap())
    }
    return [
        {"name": name, "old": old_rows[name]["configured"], "new": new_rows[name]["configured"]}
        for name in sorted(weights)
    ]


def total_cap() -> int:
    """The host `admission.total_cap` the effective shares contend for.

    The one resolver for the contendable total: the share verb, the
    registry check and the share set all read it here, never through a
    second `settings.load` spelling.
    """
    return settings.load(root=None)["admission.total_cap"]


def _check_writable(path: str) -> None:
    """Refuse an unwritable registration target before any write (exit 4)."""
    if os.path.exists(path):
        writable = os.access(path, os.W_OK)
    else:
        writable = os.access(os.path.dirname(path) or ".", os.W_OK)
    if not writable:
        raise ProjectsError(f"{path}: cannot write the registration: permission denied")


def for_root(root: str | None, registered: list[Project] | None = None) -> Project | None:
    """The project whose root equals the realpath of `root`, or None.

    None means no registration claims this ops root: a single-project
    host. Reads the registry when no project list is given.
    """
    if not root:
        return None
    want = os.path.realpath(root)
    for project in registered if registered is not None else load_all():
        if os.path.realpath(project.root) == want:
            return project
    return None


def unit_prefix(
    root: str | None, resolved: settings.Resolved, registered: list[Project] | None = None
) -> str:
    """This root's unit prefix, the one place that decides it.

    The registration's prefix when one claims the root, else the
    `agents.unit_prefix` setting. Launch, admission and stop read it
    through the target; the projects verb reads the registrations it
    comes from.
    """
    project = for_root(root, registered)
    if project is not None:
        return project.unit_prefix
    return resolved["agents.unit_prefix"]


def limits(
    found: list[Project],
    *,
    total_cap: int,
    repo_cap: int,
    reserve: int = admission.DEFAULT_RESERVE_FOR_RESUMES,
) -> admission.Limits:
    """The admission limits for these projects, validated.

    A ceiling above the host total is clamped to it. Floors that promise
    more than the total holds are a LimitsError naming the numbers, as
    is a bad reserve. ``reserve`` holds that many total slots back from
    fresh starts for resumes and reviews; it defaults to the registered
    `admission.reserve_for_resumes` holdback, so a caller that names no
    reserve keeps it instead of silently disabling it. Zero admits like
    before.
    """
    table = {}
    for project in found:
        ceiling = project.ceiling
        if ceiling is not None and ceiling > total_cap:
            ceiling = total_cap
        table[project.name] = {"floor": project.floor, "ceiling": ceiling}
    built = admission.Limits(total=total_cap, projects=table, repo_cap=repo_cap, reserve=reserve)
    admission.validate_limits(built)
    return built


def _effective_cap(project: Project, total_cap: int) -> int | None:
    """The slots `project` may still take: its ceiling clamped to the host total.

    The same clamp `limits` applies for the count gate, so the budget
    split and the count admission agree on who can start agents. None
    (uncapped) reads as the whole total.
    """
    if project.ceiling is None:
        return total_cap
    return min(project.ceiling, total_cap)


def budget_shares(found: list[Project], *, total_cap: int) -> dict[str, dict]:
    """The resource shares for the host budget split, keyed by project name.

    The one resolver for which projects share the budget: the budget
    derivation, the slice reconciliation and the doctor row all read it,
    so the can-this-project-launch rule lives in exactly one place.

    A project whose effective cap is 0 (a ceiling of 0, or a host total
    of 0) can start no agent, so it reserves nothing: its weight and
    floors read as zero, and a floor on it is ignored. Its name stays in
    the table with its configured ceilings, so its own share caps at
    zero and raising the ceiling restores its old share on the next
    launch. Every other project passes its `[resources]` table through
    unchanged.
    """
    shares = {}
    for project in found:
        table = dict(project.resources or {})
        if _effective_cap(project, total_cap) == 0:
            table["weight"] = 0
            for key in _RESOURCE_FLOORS.values():
                table[key] = 0
            for key in _RESOURCE_CEILINGS.values():
                table.setdefault(key, None)
        shares[project.name] = table
    return shares


def check_and_sources(
    config_dir: str | None = None,
) -> tuple[list[str], list[tuple[str, str, str | None]]]:
    """Registry problems plus every resolving entry, in one pass.

    Returns (problems, sources): `sources` holds one (project, entry,
    source file) per resolving eligibility entry, sorted by project
    name like `load_all`. Each policy module imports once here, never
    calling the entry function; projects without an entry and entries
    that do not resolve are skipped in `sources` and reported in
    `problems`. [] problems means every registration is usable; a
    missing registry dir counts as usable. The one loader for both
    answers, so one pass never imports a policy twice.
    """
    try:
        found = load_all(config_dir)
    except ProjectsError as err:
        return [str(err)], []
    try:
        total = total_cap()
    except settings.SettingsError as err:
        return [str(err)], []
    problems = []
    sources = []
    for project in found:
        if project.ceiling is not None and project.ceiling > total:
            problems.append(
                f"project {project.name} asks ceiling {project.ceiling}, host allows {total}"
            )
        if project.eligibility is None:
            continue
        try:
            policy = eligibility.load_policy(
                project.eligibility, project=project.name, base=project.root
            )
        except eligibility.EligibilityError as err:
            problems.append(str(err))
        else:
            sources.append((project.name, project.eligibility, policy.source))
    return problems, sources


def policy_sources(config_dir: str | None = None) -> list[tuple[str, str, str | None]]:
    """Every resolving eligibility entry as (project, entry, source file).

    Sorted by project name, like `load_all`. Projects without an entry
    and entries that do not resolve are skipped: `check` already
    reports the broken ones. Resolving imports the policy module but
    never calls the entry function. One pass through
    `check_and_sources`; see it for the shared loader.
    """
    return check_and_sources(config_dir)[1]


def check(config_dir: str | None = None) -> list[str]:
    """Problems with the registry: bad files, ceilings above the host total,
    and eligibility entries that do not resolve.

    [] means every registration is usable. A missing registry dir counts
    as usable: the host just holds one unregistered project. Resolving
    imports the policy module but never calls the entry function. One
    pass through `check_and_sources`; see it for the shared loader.
    """
    return check_and_sources(config_dir)[0]
