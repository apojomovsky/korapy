"""The drive backfill: release held low tickets into leftover slots.

The loop holds low-priority review findings with the hold label so a
burst of them cannot collide; the plan then counts only unheld work,
so an idle fleet with nothing but held tickets reports "nothing
startable" and nothing alarms. The backfill is the deterministic
first piece that closes that gap: when a project has release room
under its ceiling and the host cap once the pass's own proceeding
rows take their slots, the pass releases a bounded few held low
tickets through the tracker interface (one comment naming the rule,
then the hold label removal), oldest first, each area releasing
only up to its limit per pass. Released tickets become startable
on the next pass; this pass never starts them.

Pure cores, thin seams: `parse_classes`, `free_slots`,
`ineligible_reason`, `duplicate_groups`, `pick` and `why_line` are
pure over plain data; `skip_category`, `skip_counts`,
`top_category`, `summary_line` and `summary_event` fold one
decision into the counts, the log line and the journal row the
pass, `--plan`, `why` and `doctor` share; `release` takes the
tracker seam, and the daily count reads one small JSON file
through the path the caller passes in. Duplicate tickets (same
title and body hash as another open ticket) never release: the
pass reports each group once.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field

from korapy import eligibility, paths, settings
from korapy import tracker as iface

#: Labels that always refuse a backfill release, whatever the class:
#: design and security reviews need the maintainer's eye, a public-interface
#: change needs its owner, and `needs-decision` waits on an answer.
BLOCKED_LABELS = ("design", "security", "public-interface", iface.NEEDS_DECISION)

#: The prefix every release comment starts with: `release()` dedups
#: re-runs on this rather than the exact room number, so a ticket
#: the next pass picks at a different position posts no second
#: comment. Spelled once, read by the comment and the dedup.
RELEASE_PREFIX = "released by backfill"

#: Shape of the day's release count file, resolved through
#: `drivestate.backfill_day_path` (the one owner of drive state
#: paths) by the pass: `{"day": "YYYY-MM-DD", "used": n}`.

#: The journal event one backfill decision writes: the pass journals
#: it, `doctor` reads the quiet streak through it, and `why` reads
#: the last proceeding counts through it. Spelled once, read everywhere.
SUMMARY_EVENT = "backfill-summary"


def _nonnegative_int(value, name):
    """One backfill bound for the settings layer: an int of zero or more."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer of zero or more, not {value!r}")
    return value


def _positive_int(value, name):
    """One backfill floor for the settings layer: a positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, not {value!r}")
    return value


def _checked_classes(value):
    """One backfill class list for the settings layer: parseable ranks."""
    parse_classes(value)
    return value


settings.register(
    "drive.backfill.enabled",
    bool,
    False,
    "release held low tickets into the release room left after the pass's proceeding rows take their slots",
)
settings.register(
    "drive.backfill.min_free_slots",
    int,
    1,
    "release room a project needs under its ceiling and the host cap before the backfill releases (free slots minus the pass's proceeding rows)",
    check=lambda raw: _positive_int(raw, "drive.backfill.min_free_slots"),
)
settings.register(
    "drive.backfill.max_per_pass",
    int,
    3,
    "held tickets one pass releases at most (0 releases nothing)",
    check=lambda raw: _nonnegative_int(raw, "drive.backfill.max_per_pass"),
)
settings.register(
    "drive.backfill.max_per_day",
    int,
    20,
    "held tickets one UTC day releases at most (0 means no daily cap)",
    check=lambda raw: _nonnegative_int(raw, "drive.backfill.max_per_day"),
)
settings.register(
    "drive.backfill.classes",
    str,
    "low",
    "comma-separated priority classes the backfill releases (default only the low class)",
    check=_checked_classes,
)
settings.register(
    "drive.backfill.require_green_default_branch",
    bool,
    True,
    "release only when the ticket's default branch reads green",
)


class BackfillError(Exception):
    """The backfill configuration or day count is unusable (exit 4 at the loop)."""


@dataclass(frozen=True)
class BackfillConfig:
    """One resolved backfill setup: plain data from host settings. Pure."""

    enabled: bool = False
    min_free_slots: int = 1
    max_per_pass: int = 3
    max_per_day: int = 20
    classes: tuple = ("low",)
    require_green: bool = True


@dataclass(frozen=True)
class HeldTicket:
    """One held candidate: plain data from the store row. Pure."""

    project: str
    repo: str
    number: int
    priority: str = ""
    labels: tuple = ()
    areas: tuple = ()
    title: str = ""
    body_hash: str = ""
    updated_at: float = 0.0
    #: The hold label this ticket is held under, resolved per project;
    #: empty reads as the caller's `hold_label`, else the default.
    hold: str = ""


@dataclass(frozen=True)
class OpenTicket:
    """One open ticket for duplicate folding: ref plus its group key. Pure."""

    repo: str
    number: int
    title: str = ""
    body_hash: str = ""


@dataclass(frozen=True)
class DuplicateGroup:
    """One folded duplicate set: its key plus every open ref. Pure."""

    key: tuple
    refs: tuple


@dataclass(frozen=True)
class PickResult:
    """One pass's backfill decision: releases, skips, and groups. Pure."""

    picked: tuple = ()
    skipped: tuple = ()
    duplicate_groups: tuple = ()


def body_hash(body) -> str:
    """The hex sha256 of a ticket body: the duplicate key's second half. Pure."""
    if not isinstance(body, str):
        body = ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def open_of(ticket: HeldTicket) -> OpenTicket:
    """The duplicate key carrier for one held candidate. Pure."""
    return OpenTicket(
        repo=ticket.repo, number=ticket.number, title=ticket.title, body_hash=ticket.body_hash
    )


def parse_classes(raw) -> tuple:
    """The backfill classes from a comma-separated setting value. Pure.

    Each name must be a known priority rank; anything else (or an
    empty value) raises ValueError naming it, so the settings layer
    reports the failure with the file and key.
    """
    if not isinstance(raw, str):
        raise ValueError(f"backfill classes must be a comma-separated string, not {raw!r}")
    names = tuple(part.strip().lower() for part in raw.split(","))
    names = tuple(name for name in names if name)
    if not names:
        raise ValueError(f"backfill classes must name at least one priority, not {raw!r}")
    for name in names:
        if name not in iface.PRIORITIES:
            raise ValueError(f"backfill classes names unknown priority {name!r}")
    return names


#: The backfill settings the one resolver reads, derived from the
#: registry so a new `drive.backfill.*` setting cannot silently drop
#: out of the resolver: the pass, `doctor` and `why` share them, so
#: the four never disagree about the layers.
BACKFILL_KEYS = tuple(key for key in settings.REGISTRY if key.startswith("drive.backfill."))


def _reject_repo_layer(resolved, where) -> None:
    """Refuse a `drive.backfill.*` key set where the pass never reads it.

    `resolved` is one repo-scoped settings load and `where` names its
    `[[repo]]` entry: a backfill key with a REPO origin is a
    BackfillError naming the entry and key, so a value the per-project
    pass would silently ignore fails closed instead. Plain mappings
    carry no origins and pass through: only a real settings load can
    mislayer a key.
    """
    values = getattr(resolved, "values", None)
    if not isinstance(values, dict):
        return
    for key in BACKFILL_KEYS:
        item = values.get(key)
        if item is not None and getattr(item, "origin", None) == settings.REPO:
            raise BackfillError(
                f"{where}: {key} is set where the pass never reads it: "
                "move it to the host config or the ops root's shared tables"
            )


def load_settings(root):
    """The settings the backfill of one project resolves from, checked.

    The host and project tables are read once each and every layer
    resolves from that one snapshot, so one caller never mixes tables
    from a concurrent edit. A caller that needs another setting beside
    the backfill config (`why` reads the hold label) takes it from this
    object and hands the same object to `resolve_config`. A `[[repo]]`
    entry setting a backfill key raises BackfillError; a broken
    settings file raises settings.SettingsError and an unusable path
    state raises paths.PathError.
    """
    host_table = settings.read_host()
    project_table = settings.read_project(root)
    project_name = settings.project_path(root)
    host_name = settings.host_config_path()

    def resolve(repo=None):
        return settings.resolve(
            host=host_table,
            project=project_table,
            repo=repo,
            host_name=host_name,
            project_name=project_name,
        )

    for name in settings.entry_names(project_table, project_name):
        _reject_repo_layer(resolve(name), f"[[repo]] {name!r}")
    return resolve()


def resolve_config(resolved=None, root=None) -> BackfillConfig:
    """The one resolver for the backfill configuration of one project.

    The same layers in the same order for every caller: the host
    config first, then the given project's ops root, so the ops
    root's shared tables win over the host and the pass, the plan
    preview, `why` and `doctor` all read what the pass would act on.
    `root` reads that project through `load_settings`, once per file;
    `root=None` reads the host layer only. `resolved` is an
    already-loaded settings object (from `load_settings` for a
    project) and excludes `root`, so no call reads a project twice. A
    `[[repo]]` entry setting one of the keys raises BackfillError,
    since the pass resolves per project and never reads the repo
    layer. Raises BackfillError naming the bad value; a broken
    settings file raises settings.SettingsError and an unusable path
    state raises paths.PathError.
    """
    if resolved is not None and root is not None:
        raise TypeError("resolve_config takes resolved or root, not both")
    if resolved is None:
        resolved = load_settings(root) if root is not None else settings.load(root=None)
    _reject_repo_layer(resolved, "settings")
    try:
        mapping = {key: resolved[key] for key in BACKFILL_KEYS}
    except (KeyError, TypeError) as err:
        raise BackfillError(f"backfill settings are unusable: {err}") from err
    return config_from_mapping(mapping)


def config_from_mapping(mapping) -> BackfillConfig:
    """One resolved config from the host settings mapping. Pure reads.

    Raises BackfillError naming the bad value, so the pass fails
    closed (exit 4) instead of releasing under a misread bound.
    """
    try:
        enabled = bool(mapping["drive.backfill.enabled"])
        min_free = mapping["drive.backfill.min_free_slots"]
        per_pass = mapping["drive.backfill.max_per_pass"]
        per_day = mapping["drive.backfill.max_per_day"]
        classes = parse_classes(mapping["drive.backfill.classes"])
        require_green = bool(mapping["drive.backfill.require_green_default_branch"])
    except (KeyError, ValueError) as err:
        raise BackfillError(f"backfill settings are unusable: {err}") from err
    try:
        _positive_int(min_free, "drive.backfill.min_free_slots")
        _nonnegative_int(per_pass, "drive.backfill.max_per_pass")
        _nonnegative_int(per_day, "drive.backfill.max_per_day")
    except ValueError as err:
        raise BackfillError(f"backfill settings are unusable: {err}") from err
    return BackfillConfig(
        enabled=enabled,
        min_free_slots=min_free,
        max_per_pass=per_pass,
        max_per_day=per_day,
        classes=classes,
        require_green=require_green,
    )


def free_slots(live_project, live_total, *, ceiling, total_cap) -> int:
    """Free slots for one project under its ceiling and the host cap. Pure.

    The tighter of the two bounds wins; a missing ceiling reads the
    host bound alone. Anything unusable reads zero, failing closed.
    """
    for value in (live_project, live_total, total_cap):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
    if ceiling is not None and (isinstance(ceiling, bool) or not isinstance(ceiling, (int, float))):
        return 0
    host_free = total_cap - live_total
    if ceiling is None:
        return max(0, int(host_free))
    return max(0, int(min(ceiling - live_project, host_free)))


def areas_overlap(first, second) -> bool:
    """Whether two area paths overlap: equal or one a strict prefix. Pure.

    The same rule the area lock reads (`eligibility.area_hold`), so a
    parent-area release never slips past a busy child area: the
    backfill refuses every overlap the gate would refuse.
    """
    first = tuple(first or ())
    second = tuple(second or ())
    length = min(len(first), len(second))
    return bool(length) and first[:length] == second[:length]


def duplicate_groups(open_tickets) -> list:
    """Open tickets folded by (title, body hash): groups of two or more. Pure.

    Sorted by key, so the pass reports each group once in stable
    order, and the doctor row counts the same groups.
    """
    by_key: dict = {}
    for ticket in open_tickets or ():
        repo = getattr(ticket, "repo", "")
        number = getattr(ticket, "number", 0)
        title = getattr(ticket, "title", "")
        digest = getattr(ticket, "body_hash", "")
        if not isinstance(title, str):
            title = ""
        if not isinstance(digest, str):
            digest = ""
        key = (title, digest)
        ref = f"{repo}#{number}"
        by_key.setdefault(key, []).append(ref)
    groups = [
        DuplicateGroup(key=key, refs=tuple(sorted(refs)))
        for key, refs in by_key.items()
        if len(refs) > 1
    ]
    groups.sort(key=lambda group: group.key)
    return groups


def _branch_state(branch_ok, repo):
    """The green reading for `repo`: True, False (red), or None. Pure."""
    if not isinstance(branch_ok, dict):
        return None
    return branch_ok.get(repo)


def _day_known(used_today) -> bool:
    """Whether this UTC day's release count reads usable. Pure.

    The one day-count predicate: `pick`, `why_line`,
    `summary_line` and `summary_event` read through it, so the four
    never disagree about a bad count and a corrupt count fails
    closed instead of resetting the daily bound.
    """
    return isinstance(used_today, int) and not isinstance(used_today, bool) and used_today >= 0


def held_label_for(ticket, hold_label=None) -> str:
    """The hold label one ticket is held under. Pure.

    The ticket's own resolved label wins (per-project settings may
    rename it); the caller's `hold_label` is the fallback and the
    default hold reads last.
    """
    held = getattr(ticket, "hold", "")
    if isinstance(held, str) and held:
        return held
    if isinstance(hold_label, str) and hold_label:
        return hold_label
    return iface.HOLD_LABEL


def static_reason(ticket, config, *, hold_label=None) -> str | None:
    """Why one held ticket must not release on its own attributes. Pure.

    Held status, class and blocked labels refuse with the cause named;
    pass-time gates (slots, branch, areas) and duplicate folding are
    judged by the caller. `why` reports this verdict on its own, so a
    read-only command never claims a slot, branch or area reading it
    cannot see.
    """
    label = held_label_for(ticket, hold_label)
    labels = tuple(ticket.labels or ())
    if label not in labels:
        return f"not held by {label!r}"
    priority = ticket.priority if isinstance(ticket.priority, str) else ""
    if priority not in config.classes:
        want = ", ".join(config.classes)
        return f"class {priority!r} not in backfill classes ({want})"
    for blocked in BLOCKED_LABELS:
        if blocked in labels:
            return f"carries blocked label {blocked!r}, backfill never releases it"
    return None


def limit_parts(entry) -> tuple:
    """`(cap, caps, prefix)`: the area limit one project releases against. Pure.

    `entry` is either the project's `area_configs_for` value
    `(prefix, hold_until_merged, fail_open, cap, caps)` or an
    already-translated `(cap, caps, prefix)` triple; anything else
    reads the single-lane default, so a project that never opted in
    releases exactly as before. The one shape translation between
    the pass map and the release decision; `pick` and `why_line`
    share it.
    """
    if isinstance(entry, (tuple, list)):
        if len(entry) == 5:
            entry = (entry[3], entry[4], entry[0])
        if len(entry) == 3:
            cap, caps, prefix = entry
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
                cap = 1
            if not isinstance(caps, dict):
                caps = {}
            if not isinstance(prefix, str):
                prefix = ""
            return (cap, caps, prefix)
    return (1, {}, "")


def ineligible_reason(
    ticket, config, *, branch_ok=None, claimed_areas=(), hold_label=None, area_limits=None
) -> str | None:
    """Why one held ticket must not release, or None when it may. Pure.

    `claimed_areas` are the ticket's own project areas under a live
    claim or a running unit, one entry per holder area (holders sharing
    an area count once each, so a limit of two sees two overlapping
    holders); `branch_ok` maps repos to the default-branch gate
    reading (True green, False red, anything else unreadable: a
    missing entry, and the `BRANCH_UNKNOWN` (no signal) and
    `BRANCH_RUNNING` (checks in flight) sentinels the gate lets
    through, all fail closed here, since the backfill only releases on
    a proven green head). `area_limits` maps project names to
    `(cap, caps, prefix)` through `limit_parts` (None reads the
    single lane, exactly as before). Attributes refuse first (see
    `static_reason`), then the area limit and the branch reading, each
    with the cause named: an area at its limit refuses naming the
    area (and the limit past one, with its overlapping count), so the
    release agrees with the gate's `area_refusal` on the same holders.
    """
    reason = static_reason(ticket, config, hold_label=hold_label)
    if reason is not None:
        return reason
    areas = tuple(tuple(area) for area in (ticket.areas or ()))
    if areas:
        cap, caps, prefix = limit_parts((area_limits or {}).get(getattr(ticket, "project", "")))
        for area in areas:
            overlapping = sum(
                1 for claimed in claimed_areas or () if areas_overlap(area, tuple(claimed))
            )
            limit = eligibility.area_limit(area, cap=cap, caps=caps, prefix=prefix)
            if overlapping < limit:
                continue
            if limit == 1:
                return f"area {'::'.join(area) or '?'} overlaps a claimed or running ticket's areas"
            return (
                f"area {'::'.join(area) or '?'} at limit {limit} with {overlapping} "
                "overlapping claimed or running areas, backfill releases nothing"
            )
    if config.require_green:
        state = _branch_state(branch_ok, ticket.repo)
        if state is not True:
            word = "red" if state is False else "unreadable"
            return f"default branch is {word}, backfill waits for green"
    return None


def static_why_line(ticket, config, *, duplicate_keys=(), hold_label=None) -> str:
    """The read-only backfill line for one held ticket. Pure.

    Attributes and duplicate folding only: the verdict `why` reports
    without a pass's slot, branch or area readings. Either
    eligible-and-waiting or the first static reason it is not.
    """
    reason = static_reason(ticket, config, hold_label=hold_label)
    if reason is not None:
        return f"held: backfill not eligible: {reason}"
    title = getattr(ticket, "title", "")
    digest = getattr(ticket, "body_hash", "")
    key = (title if isinstance(title, str) else "", digest if isinstance(digest, str) else "")
    if key in set(duplicate_keys or ()):
        return "held: backfill not eligible: duplicate of another open ticket"
    return "held: eligible for backfill, waiting for slot"


def _sort_key(ticket):
    """Oldest first; unreadable timestamps sort last. Pure."""
    updated = getattr(ticket, "updated_at", 0.0)
    if isinstance(updated, bool) or not isinstance(updated, (int, float)):
        updated = float("inf")
    return (updated, str(getattr(ticket, "repo", "")), int(getattr(ticket, "number", 0) or 0))


def _taken_slots(value) -> int:
    """One project's proceeding rows as a slot count: a bad reading is none. Pure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return 0
    return int(value)


def _earlier_text(released_here) -> str:
    """The `minus N earlier release(s)` term every net-room surface names. Pure.

    Spelled once: the room fragment and the pass's no-room skip
    reason read through it, so the parenthetical audits the same
    arithmetic the pass releases against. Empty at zero.
    """
    already = _taken_slots(released_here)
    if already <= 0:
        return ""
    if already == 1:
        return " minus 1 earlier release"
    return f" minus {already} earlier releases"


def release_room(have, taken) -> int:
    """One project's release room: free slots minus proceeding rows. Pure.

    The gross room resolver: `why_line`, the summary line and event
    read the decision-time room through it. `pick` releases against
    the net room via `release_room_net`, which subtracts this pass's
    earlier releases for the per-ticket surfaces.
    """
    if isinstance(have, bool) or not isinstance(have, (int, float)):
        have = 0
    return int(have) - _taken_slots(taken)


def release_room_net(have, taken, released_here=0) -> int:
    """One project's release room net of this pass's earlier releases. Pure.

    The one net-room resolver: `pick`, the release comment and the
    drive's per-ticket lines read through it, and the pass's
    no-room skip decision reads through it while its reason names
    the same term through `_earlier_text`, so the room the pass
    releases against is the room every surface names. Clamped at
    zero: a bad reading names no room and releases nothing extra.
    """
    return max(0, release_room(have, taken) - _taken_slots(released_here))


def release_room_text(have, taken, released_here=0) -> str:
    """The `with N release room (...)` fragment every surface names. Pure.

    The parenthetical names every subtracted term, so the arithmetic
    always audits; the earlier-release term appears only when
    nonzero. The one wording for the release comment and the drive's
    per-ticket lines.
    """
    if isinstance(have, bool) or not isinstance(have, (int, float)):
        count = 0
    else:
        count = int(have)
    rows = _taken_slots(taken)
    already = _taken_slots(released_here)
    earlier = _earlier_text(already)
    return (
        f"with {release_room_net(have, taken, already)} release room "
        f"({max(0, count)} free slots minus {rows} proceeding rows{earlier})"
    )


def pick(
    tickets,
    open_tickets,
    *,
    config,
    free_slots,
    proceeding=None,
    branch_ok=None,
    claimed_areas=None,
    used_today=0,
    hold_label=None,
    area_limits=None,
    area_errors=None,
) -> PickResult:
    """The pass's backfill decision over held candidates. Pure.

    `free_slots` maps project names to free slots under their
    ceiling and the host cap; `proceeding` maps project names to
    the pass's own proceeding rows, each taking one slot; the
    release room is the remainder (`free - proceeding`), net of
    this pass's earlier releases for the same project, and a
    project releases only while its net room reaches
    `config.min_free_slots`. `claimed_areas` maps project names to
    their claimed or running areas (one entry per holder area);
    `branch_ok` maps repos to the default-branch reading;
    `used_today` counts this UTC day's releases against
    `config.max_per_day` (zero means no daily cap). An unreadable
    `used_today` (a bool, a non-integer or a negative count) fails
    closed: every ticket skips naming the day count. `area_limits`
    maps project names to `(cap, caps, prefix)` through
    `limit_parts` (None reads the single lane); `area_errors` maps
    project names to their unresolvable area configuration, and a
    ticket in such a project stays held naming it, failing closed.
    Order is oldest first with each area releasing only up to its
    limit per project (one release per area at the default limit of one);
    duplicates never release and each group reports once.
    """
    groups = duplicate_groups(open_tickets)
    dup_keys = {group.key for group in groups}
    label = hold_label if isinstance(hold_label, str) and hold_label else iface.HOLD_LABEL
    day_unknown = not _day_known(used_today)
    if config.max_per_day > 0 and not day_unknown:
        remaining = max(0, config.max_per_day - used_today)
    else:
        remaining = None
    slots = free_slots if isinstance(free_slots, dict) else {}
    underway = proceeding if isinstance(proceeding, dict) else {}
    claimed = claimed_areas if isinstance(claimed_areas, dict) else {}
    ordered = sorted(tickets or (), key=_sort_key)
    picked: list = []
    skipped: list = []
    used_areas: dict = {}
    released_here: dict = {}

    def skip(ticket, reason):
        skipped.append((ticket, reason))

    for ticket in ordered:
        if not config.enabled:
            skip(ticket, "backfill disabled, held for the maintainer")
            continue
        if day_unknown:
            skip(ticket, "day count unreadable, backfill waits")
            continue
        project = getattr(ticket, "project", "")
        area_problem = (area_errors or {}).get(project) if isinstance(area_errors, dict) else None
        if area_problem is not None:
            skip(ticket, f"area limits misconfigured, backfill releases nothing ({area_problem})")
            continue
        have = slots.get(project, 0)
        if isinstance(have, bool) or not isinstance(have, (int, float)):
            have = 0
        if have < config.min_free_slots:
            skip(
                ticket,
                f"project {project} has {int(have)} free slots, "
                f"backfill needs {config.min_free_slots}",
            )
            continue
        taken = _taken_slots(underway.get(project, 0))
        already = released_here.get(project, 0)
        room = release_room_net(have, taken, already)
        if room < config.min_free_slots:
            skip(
                ticket,
                f"project {project} has no room for a release: "
                f"{int(have)} free slots with {taken} proceeding rows"
                f"{_earlier_text(already)}, "
                f"backfill needs {config.min_free_slots}",
            )
            continue
        if remaining is not None and remaining <= 0:
            skip(ticket, f"daily bound exhausted (used {used_today} of {config.max_per_day})")
            continue
        title = getattr(ticket, "title", "")
        digest = getattr(ticket, "body_hash", "")
        if (
            title if isinstance(title, str) else "",
            digest if isinstance(digest, str) else "",
        ) in dup_keys:
            skip(ticket, "duplicate of another open ticket, reported once as a group")
            continue
        reason = ineligible_reason(
            ticket,
            config,
            branch_ok=branch_ok,
            claimed_areas=claimed.get(project, ()),
            hold_label=label,
            area_limits=area_limits,
        )
        if reason is not None:
            skip(ticket, reason)
            continue
        areas = tuple(tuple(area) for area in (getattr(ticket, "areas", None) or ()))
        if areas:
            cap, caps, prefix = limit_parts(
                (area_limits or {}).get(project) if isinstance(area_limits, dict) else None
            )
            claimed_here = list(claimed.get(project, ()))
            used_here = used_areas.get(project, ())
            full = []
            for area in areas:
                limit = eligibility.area_limit(area, cap=cap, caps=caps, prefix=prefix)
                count = sum(
                    1
                    for seen in list(claimed_here) + list(used_here)
                    if areas_overlap(area, tuple(seen))
                )
                if count >= limit:
                    full.append((area, limit, count))
            if full:
                area, limit, count = full[0]
                skip(
                    ticket,
                    f"area {'::'.join(area) or '?'} at limit {limit} with {count} "
                    "overlapping claimed or released areas, backfill releases nothing",
                )
                continue
        if config.max_per_pass <= 0:
            skip(ticket, "per-pass bound is zero, backfill releases nothing")
            continue
        if len(picked) >= config.max_per_pass:
            skip(ticket, f"per-pass bound reached ({config.max_per_pass})")
            continue
        picked.append(ticket)
        released_here[project] = released_here.get(project, 0) + 1
        if areas:
            used_areas.setdefault(project, []).extend(areas)
        if remaining is not None:
            remaining -= 1
    return PickResult(picked=tuple(picked), skipped=tuple(skipped), duplicate_groups=tuple(groups))


def why_line(
    ticket,
    config,
    *,
    free_slots,
    proceeding=None,
    branch_ok=None,
    claimed_areas=None,
    used_today=0,
    duplicate_keys=(),
    hold_label=None,
    area_limits=None,
) -> str:
    """The `korapy why` line for one held ticket. Pure.

    Either eligible-and-waiting or the first reason it is not, so the
    line reads the same words the pass would log. `area_limits` maps
    project names to `(cap, caps, prefix)` through `limit_parts`, so
    the verdict agrees with the pass on the same holders.
    """
    label = hold_label if isinstance(hold_label, str) and hold_label else iface.HOLD_LABEL
    if not config.enabled:
        return "held: backfill disabled"
    if not _day_known(used_today):
        return "held: backfill not eligible: day count unreadable, backfill waits"
    slots = free_slots if isinstance(free_slots, dict) else {}
    underway = proceeding if isinstance(proceeding, dict) else {}
    project = getattr(ticket, "project", "")
    have = slots.get(project, 0)
    if isinstance(have, bool) or not isinstance(have, (int, float)):
        have = 0
    if have < config.min_free_slots:
        return (
            f"held: backfill not eligible: project {project} has {int(have)} "
            f"free slots, backfill needs {config.min_free_slots}"
        )
    taken = _taken_slots(underway.get(project, 0))
    if release_room(have, taken) < config.min_free_slots:
        return (
            f"held: backfill not eligible: project {project} has no room for a release: "
            f"{int(have)} free slots with {taken} proceeding rows, "
            f"backfill needs {config.min_free_slots}"
        )
    if config.max_per_day > 0 and used_today >= config.max_per_day:
        return f"held: backfill not eligible: daily bound exhausted (used {used_today} of {config.max_per_day})"
    title = getattr(ticket, "title", "")
    digest = getattr(ticket, "body_hash", "")
    key = (title if isinstance(title, str) else "", digest if isinstance(digest, str) else "")
    if key in set(duplicate_keys or ()):
        return "held: backfill not eligible: duplicate of another open ticket"
    claimed = claimed_areas if isinstance(claimed_areas, dict) else {}
    reason = ineligible_reason(
        ticket,
        config,
        branch_ok=branch_ok,
        claimed_areas=claimed.get(project, ()),
        hold_label=label,
        area_limits=area_limits,
    )
    if reason is not None:
        return f"held: backfill not eligible: {reason}"
    return "held: eligible for backfill, waiting for slot"


def skip_category(reason) -> str:
    """The summary bucket for one `pick` skip reason. Pure.

    Every reason `pick` reports lands in exactly one bucket, so the
    summary counts always add to the skipped total; anything new
    reads `other` instead of vanishing. The one vocabulary for the
    verdict: the pass summary, the plan preview and the doctor row
    read through this, never a re-spelled substring.
    """
    if not isinstance(reason, str) or not reason:
        return "other"
    if "backfill disabled" in reason:
        return "disabled"
    if "no room" in reason:
        return "no-room"
    if "free slots" in reason:
        return "no-free-slot"
    if "daily bound" in reason:
        return "daily-bound"
    if "day count unreadable" in reason:
        return "day-unknown"
    if "duplicate of another open ticket" in reason:
        return "duplicate"
    if "not held by" in reason:
        return "not-held"
    if "not in backfill classes" in reason:
        return "label-class"
    if "blocked label" in reason:
        return "blocked-label"
    if "overlaps a claimed or running" in reason:
        return "area-overlap"
    if "overlapping claimed or running" in reason:
        return "area-overlap"
    if "overlapping claimed or released" in reason:
        return "area-per-pass"
    if "default branch is" in reason:
        return "branch-not-green"
    if "per-pass bound" in reason:
        return "per-pass-bound"
    return "other"


def skip_counts(found) -> dict:
    """The skip reasons of one decision folded into buckets. Pure."""
    counts: dict = {}
    for _, reason in found.skipped or ():
        bucket = skip_category(reason)
        counts[bucket] = counts.get(bucket, 0) + 1
    return counts


def top_category(counts) -> str | None:
    """The most common skip bucket, ties broken alphabetically. Pure."""
    if not counts:
        return None
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def summary_line(found, *, free_slots, proceeding=None, config, used_today, preview=False) -> str:
    """The one line every pass logs for its backfill decision. Pure.

    Held, released (or would-release in a preview), the skip counts
    per bucket, the free slots, the proceeding rows and the release
    room per project, and the daily bound with its used count, so a
    pass that releases nothing still explains itself in one line.
    """
    counts = skip_counts(found)
    held = len(found.picked or ()) + len(found.skipped or ())
    released = len(found.picked or ())
    if counts:
        ordered = sorted(counts, key=lambda bucket: (-counts[bucket], bucket))
        skipped = "skipped=" + ",".join(f"{bucket}:{counts[bucket]}" for bucket in ordered)
    else:
        skipped = "skipped=-"
    slots = free_slots if isinstance(free_slots, dict) else {}
    underway = proceeding if isinstance(proceeding, dict) else {}
    names = sorted(set(slots) | set(underway))
    if names:
        rooms = {}
        for name in names:
            rooms[name] = release_room(slots.get(name, 0), underway.get(name, 0))
        free = "free=" + ",".join(f"{name}:{slots.get(name, 0)}" for name in names)
        taken = "proceeding=" + ",".join(
            f"{name}:{_taken_slots(underway.get(name, 0))}" for name in names
        )
        room = "release_room=" + ",".join(f"{name}:{rooms[name]}" for name in names)
    else:
        free = "free=-"
        taken = "proceeding=-"
        room = "release_room=-"
    day_ok = _day_known(used_today)
    used_text = str(used_today) if day_ok else "-"
    if config.max_per_day > 0:
        daily = f"daily={used_text}/{config.max_per_day}"
    else:
        daily = f"daily={used_text}/off"
    verb = "would-release" if preview else "released"
    head = "backfill: preview:" if preview else "backfill: summary:"
    return f"{head} held={held} {verb}={released} {skipped} {free} {taken} {room} {daily}"


def summary_event(found, *, free_slots, proceeding=None, config, used_today, released, at) -> dict:
    """One decision as a journal row: counts the doctor streak reads. Pure.

    JSON-safe plain data: the release count, the held total, the
    skip counts per bucket, the free slots, the proceeding rows and
    the release room per project, the daily bound with its used
    count and the top bucket, stamped with the pass clock `at`.
    """
    slots = free_slots if isinstance(free_slots, dict) else {}
    underway = proceeding if isinstance(proceeding, dict) else {}
    free: dict = {}
    taken: dict = {}
    room: dict = {}
    for project in sorted(set(slots) | set(underway)):
        try:
            have = int(slots.get(project, 0))
        except (TypeError, ValueError):
            have = 0
        free[str(project)] = have
        count = _taken_slots(underway.get(project, 0))
        taken[str(project)] = count
        room[str(project)] = release_room(have, count)
    counts = skip_counts(found)
    held = len(found.picked or ()) + len(found.skipped or ())
    day_ok = _day_known(used_today)
    return {
        "event": SUMMARY_EVENT,
        "at": at,
        "released": int(released),
        "held": held,
        "skipped": counts,
        "free": free,
        "proceeding": taken,
        "release_room": room,
        "used": used_today if day_ok else -1,
        "cap": config.max_per_day,
        "top": top_category(counts),
    }


def release_comment_text(free, proceeding, released_here=0) -> str:
    """The comment a release posts: the room net of earlier releases. Pure.

    `released_here` counts this pass's earlier releases for the same
    project, each taking one slot, so the second release in a pass
    names the room left after the first, with the earlier releases
    spelled out in the parenthetical. A bad reading releases nothing
    extra: it counts none.
    """
    return f"{RELEASE_PREFIX} {release_room_text(free, proceeding, released_here)}"


def release(tracker, repo, number, *, hold_label, free_slots, proceeding, released_here=0) -> str:
    """Release one held ticket through the tracker: comment, then unhold. Impure.

    Posts the rule comment (once: a re-run that finds any release
    comment skips the post) and removes the hold label through the
    tracker interface. The comment names the release room net of
    `released_here`, this pass's earlier releases for the same
    project, so the second release in a pass does not restate the
    first one's room. A ticket that no longer carries the hold
    reads `"already-released"` and writes nothing, so a re-run
    converges. Tracker failures raise for the caller, which warns
    and continues with the next ticket.
    """
    label = hold_label if isinstance(hold_label, str) and hold_label else iface.HOLD_LABEL
    item = tracker.item(repo, number)
    labels = getattr(item, "labels", None) or ()
    if label not in labels:
        return "already-released"
    marker = release_comment_text(free_slots, proceeding, released_here=released_here)
    bodies = tracker.comments(repo, number)
    existing = tuple(bodies) if bodies is not None else ()
    if not any(isinstance(body, str) and body.startswith(RELEASE_PREFIX) for body in existing):
        tracker.comment(repo, number, marker)
    tracker.remove_label(repo, number, label, hold_label=label)
    return "released"


def read_used(path, today) -> int:
    """This UTC day's release count: 0 with no file or another day. Pure read.

    Raises BackfillError naming the path when the file is present
    but unreadable or corrupt, so the pass fails closed instead of
    releasing past a day bound it cannot read.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as err:
        raise BackfillError(f"backfill day count {path} is unreadable: {err}") from err
    if not isinstance(record, dict) or record.get("day") != today:
        return 0
    used = record.get("used", 0)
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        raise BackfillError(f"backfill day count {path} is corrupt")
    return used


def record_release(path, today) -> int:
    """Count one release toward this UTC day, returning the new total. Impure."""
    used = read_used(path, today) + 1
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    paths.atomic_write_text(path, json.dumps({"day": today, "used": used}, sort_keys=True) + "\n")
    return used
