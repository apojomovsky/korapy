"""Admission: one pure decision over the host total, floors and ceilings.

A host has a total cap, and each project a floor and a ceiling. With the
total reached by one project, another gets only its floor. Admission is
decided against live state, never a cached count: every start, skip and
resume is explained by the returned verdict.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from korapy import settings

#: Slots a host admits in total before floors and forced starts apply.
DEFAULT_TOTAL_CAP = 4
#: Slots admitted per repo; zero means no per-repo cap.
DEFAULT_REPO_CAP = 0
#: Agent slots (plus their matching resource share) held back from
#: fresh starts for resumes and reviews.
DEFAULT_RESERVE_FOR_RESUMES = 1
#: Load per cpu above this factor times the core count refuses fresh starts.
DEFAULT_MAX_LOAD_FACTOR = 1.2
#: Consecutive passes with unreadable host load before fresh starts refuse.
DEFAULT_MAX_UNKNOWN_PASSES = 3

settings.register(
    "admission.total_cap",
    int,
    DEFAULT_TOTAL_CAP,
    "live plus pending agents the host admits in total",
)
settings.register(
    "admission.repo_cap", int, DEFAULT_REPO_CAP, "live plus pending agents per repo (0 means none)"
)
settings.register(
    "admission.reserve_for_resumes",
    int,
    DEFAULT_RESERVE_FOR_RESUMES,
    "agent slots (plus their matching resource share, and the same slice "
    "inside each project's share) never given to fresh starts: resumes, "
    "fixes and reviews may use them, up to the reserve past the share cap "
    "(0 admits like before; an empty share still admits a fitting fresh start)",
)
settings.register(
    "admission.max_load_factor",
    float,
    DEFAULT_MAX_LOAD_FACTOR,
    "one-minute load per cpu above this refuses fresh starts",
)
settings.register(
    "admission.max_unknown_passes",
    int,
    DEFAULT_MAX_UNKNOWN_PASSES,
    "consecutive passes with unreadable host load before fresh starts refuse",
)

#: Verdict codes. Stable strings: callers branch on them.
OK = "ok"
PROJECT_CEILING = "project-ceiling"
REPO_CAP = "repo-cap"
TOTAL_FULL = "total-full"
RESERVE = "reserve"
LOAD = "load"

#: Request kinds that start a fresh agent: only these wait for the load
#: and only these are held back by the resume reserve.
FRESH_KINDS = ("start", "research")

#: Request kinds carrying in-flight work: these may use the reserve and
#: are ordered before fresh starts in the pass.
WAITING_KINDS = ("resume", "fix", "review")

#: Every dispatch kind: fresh starts plus the in-flight work that may use
#: the reserve. The one tuple of valid kinds: the launch gate, the policy
#: answers, the gate order and the timeline all read it or its two parts,
#: never a tuple of their own.
KINDS = FRESH_KINDS + WAITING_KINDS


def check_reserve(value):
    """`value` as usable reserved slots, else a LimitsError naming it.

    The one check for `admission.reserve_for_resumes`: a whole number
    of zero or more, so a negative, fractional, boolean or non-numeric
    reserve refuses the pass (exit 4) instead of silently blocking
    every fresh start or quietly disabling the holdback.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LimitsError(
            f"admission.reserve_for_resumes {value!r} must be a whole number of zero or more"
        )
    return value


class LimitsError(Exception):
    """A limits table is unusable: negative, over-ceiling, or over-total (exit 4)."""

    exit_code = 4


@dataclass(frozen=True)
class Request:
    """One admission question: who wants a slot, for which ticket, and how."""

    project: str
    repo: str
    ticket: int
    kind: str = "start"
    dispatch_now: bool = False


@dataclass(frozen=True)
class State:
    """Live and pending occupants, each a ``(project, repo, ticket)`` triple.

    A ticket in both counts once. A pending resume holds a slot. A ticket
    in review with no agent is in neither list. ``forced`` holds the live
    or pending tickets that started with ``dispatch_now``; each raises the
    effective total by one, so a forced start never consumes a normal slot.
    """

    live: Sequence[tuple[str, str, int]] = ()
    pending: Sequence[tuple[str, str, int]] = ()
    forced: Sequence[tuple[str, str, int]] = ()


@dataclass(frozen=True)
class Limits:
    """The host total, the per-repo cap, and each known project's floor and ceiling.

    ``projects`` maps a name to ``{"floor": int, "ceiling": int | None}``;
    a missing project means floor zero and no ceiling. ``repo_cap`` zero
    means no per-repo cap. ``reserve`` holds that many total slots back
    from fresh starts for resumes and reviews; zero admits like before.
    Per-project floors and ceilings come from the caller; only the host
    totals live in settings.
    """

    total: int = DEFAULT_TOTAL_CAP
    projects: dict = field(default_factory=dict)
    repo_cap: int = DEFAULT_REPO_CAP
    #: Agent slots held back from fresh starts for resumes and reviews.
    #: Zero admits like before.
    reserve: int = DEFAULT_RESERVE_FOR_RESUMES


@dataclass(frozen=True)
class Verdict:
    """One admission answer, with the counts it was decided from."""

    allowed: bool
    code: str
    reason: str
    total: int
    effective: int
    project: int
    repo: int


def _occupants(state):
    """Live plus pending tickets, each counted once."""
    return {tuple(entry) for entry in list(state.live) + list(state.pending)}


def bounds(entry):
    """A project's ``(floor, ceiling)``: zero and none when unknown.

    Shared with the dispatch pass, whose total-full shortcut reads the
    same floors the gate admits against.
    """
    entry = entry or {}
    return entry.get("floor", 0), entry.get("ceiling")


def check_load_factor(value):
    """`value` as a usable load factor, else a LimitsError naming it.

    The one check for `admission.max_load_factor`: the drive gate
    resolves through it, so a zero, negative, non-finite or
    non-numeric factor refuses the pass (exit 4) instead of silently
    passing or blocking everything. The launch re-check enforces caps
    without re-reading load, so a spike between the pass and the start
    is not re-checked.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LimitsError(f"admission.max_load_factor {value!r} must be a number above zero")
    if not math.isfinite(value) or value <= 0:
        raise LimitsError(f"admission.max_load_factor {value!r} must be a number above zero")
    return float(value)


def check_unknown_passes(value):
    """`value` as a usable blind-pass limit, else a LimitsError naming it.

    The one check for `admission.max_unknown_passes`: a positive
    integer, so a zero, negative, non-integer or boolean limit refuses
    the pass (exit 4) instead of wedging the fleet shut on the first
    blind reading or never failing closed at all.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise LimitsError(f"admission.max_unknown_passes {value!r} must be a positive integer")
    return value


def load_refusal(
    load_per_cpu, max_load_factor, *, described, unknown_passes=0, max_unknown_passes=None
):
    """The refusal reason when `load_per_cpu` trips the factor, else None.

    Pure: the caller passes the measured load per cpu (None reading as
    unknown), the checked factor, and the consecutive-blind count in,
    so no reading here can go stale. A hot host refuses with the
    numbers, so `drive --plan` and the pass summary report it like any
    other gate. An unreadable sensor stays fail-open while the blind
    run stays under the limit: a transient `/proc` hiccup degrades to
    no backoff rather than a broken launch. Past
    `max_unknown_passes` (None reads the default) consecutive blind
    passes, fresh starts refuse until the sensor recovers, so a dead
    reader cannot wedge the fleet open forever; the caller keeps the
    cross-pass count the one-pass gate does not keep. This matches the
    host-wide precedent (`pressure` readings and saturation, the lane
    hot check, the quota gate's default): every other unreadable
    reading decides on the half it can see.
    """
    factor = check_load_factor(max_load_factor)
    if load_per_cpu is None:
        if max_unknown_passes is None:
            limit = DEFAULT_MAX_UNKNOWN_PASSES
        else:
            limit = check_unknown_passes(max_unknown_passes)
        if (
            isinstance(unknown_passes, bool)
            or not isinstance(unknown_passes, int)
            or unknown_passes < 0
        ):
            streak = 0
        else:
            streak = unknown_passes
        if streak >= limit:
            return (
                f"{described} refused: host load unreadable for {streak} "
                f"consecutive passes (past max {limit}), new starts wait "
                "for the sensor to recover"
            )
        return None
    if load_per_cpu > factor:
        return (
            f"{described} refused: host load {load_per_cpu:.1f} per cpu "
            f"above max {factor:.1f}, new starts wait for the load to drop"
        )
    return None


def admit(request, state, limits):
    """Whether ``request`` may start now against ``state`` under ``limits``.

    Pure: the caller passes the live state in, so no count here can go
    stale. The project ceiling and the repo cap hold even for
    ``dispatch_now``; only the total check is skipped by it. Past a full
    total, a project below its floor is still allowed: that is the floor.
    Fresh starts (``FRESH_KINDS``) are refused once the used count
    reaches the effective total minus the reserve: the reserve is never
    a fresh slot, so a project below its floor still waits inside the
    band. Past a truly full total the floor rule still admits: there
    the floor is fairness, not the reserve. Resumes, fixes and reviews
    may use the reserve.
    """
    occupants = _occupants(state)
    forced = {tuple(entry) for entry in state.forced} & occupants
    used = len(occupants)
    effective = limits.total + len(forced)
    project_used = sum(1 for entry in occupants if entry[0] == request.project)
    repo_used = sum(1 for entry in occupants if entry[1] == request.repo)
    floor, ceiling = bounds(limits.projects.get(request.project))
    described = f"{request.kind} {request.project} {request.repo}#{request.ticket}"
    reserve = check_reserve(limits.reserve)

    if ceiling is not None and project_used >= ceiling:
        return Verdict(
            False,
            PROJECT_CEILING,
            f"{described} refused: {request.project} at {project_used} of {ceiling} ceiling",
            used,
            effective,
            project_used,
            repo_used,
        )
    if limits.repo_cap and repo_used >= limits.repo_cap:
        return Verdict(
            False,
            REPO_CAP,
            f"{described} refused: {request.repo} at {repo_used} of {limits.repo_cap} repo cap",
            used,
            effective,
            project_used,
            repo_used,
        )
    if not request.dispatch_now and used >= effective:
        if project_used < floor:
            return Verdict(
                True,
                OK,
                f"{described} allowed: total full ({used} of {effective}) "
                f"but {request.project} below its floor "
                f"({project_used} of {floor})",
                used,
                effective,
                project_used,
                repo_used,
            )
        return Verdict(
            False,
            TOTAL_FULL,
            f"{described} refused: host full ({used} of {effective}); "
            f"{request.project} at {project_used}, floor {floor}",
            used,
            effective,
            project_used,
            repo_used,
        )
    if (
        not request.dispatch_now
        and request.kind in FRESH_KINDS
        and reserve
        and used >= effective - reserve
    ):
        return Verdict(
            False,
            RESERVE,
            f"{described} refused: host full ({used} of {effective}); "
            f"reserve {reserve} slot(s) held for resumes and reviews "
            "(admission.reserve_for_resumes)",
            used,
            effective,
            project_used,
            repo_used,
        )
    return Verdict(
        True,
        OK,
        f"{described} allowed: {used} of {effective} slots taken",
        used,
        effective,
        project_used,
        repo_used,
    )


def validate_limits(limits):
    """Raise LimitsError when ``limits`` cannot admit anything sane.

    Floors summing above the total promise slots that do not exist; a
    floor above its ceiling admits nothing; a negative number is never a
    cap. A reserve above the total names more held-back slots than exist,
    so it refuses like any other unusable number. A reserve equal to the
    total is drain mode, not a typo: every slot is held back, so fresh
    starts wait with the reserve verdict while resumes, fixes and reviews
    still pass. Each message names the offending numbers.
    """
    if limits.total < 0:
        raise LimitsError(f"admission.total_cap {limits.total} must be zero or more")
    if limits.repo_cap < 0:
        raise LimitsError(f"admission.repo_cap {limits.repo_cap} must be zero or more")
    check_reserve(limits.reserve)
    if limits.reserve > limits.total:
        raise LimitsError(
            f"admission.reserve_for_resumes {limits.reserve} holds back more "
            f"than admission.total_cap {limits.total}: no fresh start could be admitted"
        )
    floors = 0
    for name in sorted(limits.projects):
        floor, ceiling = bounds(limits.projects[name])
        if floor < 0:
            raise LimitsError(f"project {name} floor {floor} must be zero or more")
        if ceiling is not None and ceiling < 0:
            raise LimitsError(f"project {name} ceiling {ceiling} must be zero or more")
        if ceiling is not None and floor > ceiling:
            raise LimitsError(f"project {name} floor {floor} is above its ceiling {ceiling}")
        floors += floor
    if floors > limits.total:
        raise LimitsError(
            f"project floors sum to {floors}, above admission.total_cap {limits.total}"
        )
