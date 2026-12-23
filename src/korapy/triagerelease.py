"""The loop's needs-triage self-release: spare capacity releases waiting tickets.

The loop only starts tickets a coordinator released by hand (removing
`needs-triage`). When the coordinator is slow, the agent cap sits
mostly empty while releasable tickets wait. The opt-in triage release
lets the loop release `needs-triage` tickets itself while fewer than
`drive.triage_release.below` agents live: a bounded few per pass and
per UTC day, highest priority first, then oldest first. An optional
milestone filter restricts the pool. Released tickets become
startable on the next pass; this pass never starts them.

Pure cores, thin seams: `parse_below`, `parse_milestones`,
`live_counts`, `static_reason`, `pick` and `summary_line` are pure
over plain data; `skip_category`, `skip_counts` and `top_category`
fold one decision into the counts, the log line and the journal row
the pass, `--plan` and `doctor` share; `release` takes the tracker
seam, and the daily count reads one small JSON file through the path
the caller passes in.
"""

import json
import os
from dataclasses import dataclass

from korapy import paths, settings
from korapy import tracker as iface

#: Labels that mark a ticket a design question: the maintainer triages
#: those by hand, so the self-release never takes them. A ticket
#: carrying either label waits, whatever else it carries.
DESIGN_QUESTION_LABELS = ("design", "question")

#: The prefix every release comment starts with: `release()` dedups
#: re-runs on this rather than the exact room, so a ticket the next
#: pass picks at a different live count posts no second comment.
#: Spelled once, read by the comment and the dedup.
RELEASE_PREFIX = "released by triage-release"

#: Shape of the day's release count file, resolved through
#: `drivestate.triage_release_day_path` (the one owner of drive state
#: paths) by the pass: `{"day": "YYYY-MM-DD", "used": n}`.

#: The journal event one self-release decision writes: the pass
#: journals it, `doctor` reads the quiet streak through it.
#: Spelled once, read everywhere.
SUMMARY_EVENT = "triage-release-summary"


def _nonnegative_int(value, name):
    """One triage-release bound for the settings layer: an int of zero or more."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be an integer of zero or more, not {value!r}")
    return value


def parse_below(value):
    """One release threshold for the settings layer: a positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"drive.triage_release.below must be a positive integer, not {value!r}")
    return value


def parse_milestones(value):
    """The milestone allowlist from a comma-separated setting value. Pure.

    Each name is a milestone title; surrounding whitespace falls away.
    Empty reads as no filter (any milestone releases), so the filter
    is opt-in inside the opt-in. Anything non-string raises
    ValueError naming it, so the settings layer reports the failure
    with the file and key.
    """
    if not isinstance(value, str):
        raise ValueError(f"milestones must be a comma-separated string, not {value!r}")
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _checked_milestones(value):
    """One milestone filter for the settings layer: parseable titles."""
    parse_milestones(value)
    return value


settings.register(
    "drive.triage_release.enabled",
    bool,
    False,
    "release needs-triage tickets into spare agent capacity without a hand release",
)
settings.register(
    "drive.triage_release.below",
    int,
    3,
    "release while fewer than this many live agents run (the fleet-is-idle line)",
    check=parse_below,
)
settings.register(
    "drive.triage_release.max_per_pass",
    int,
    2,
    "needs-triage tickets one pass releases at most (0 releases nothing)",
    check=lambda raw: _nonnegative_int(raw, "drive.triage_release.max_per_pass"),
)
settings.register(
    "drive.triage_release.max_per_day",
    int,
    10,
    "needs-triage tickets one UTC day releases at most (0 means no daily cap)",
    check=lambda raw: _nonnegative_int(raw, "drive.triage_release.max_per_day"),
)
settings.register(
    "drive.triage_release.milestones",
    str,
    "",
    "comma-separated milestone titles the release restricts itself to (empty releases any milestone)",
    check=_checked_milestones,
)


class TriageReleaseError(Exception):
    """The triage-release configuration or day count is unusable (exit 4 at the loop)."""


@dataclass(frozen=True)
class TriageReleaseConfig:
    """One resolved self-release setup: plain data from host settings. Pure."""

    enabled: bool = False
    below: int = 3
    max_per_pass: int = 2
    max_per_day: int = 10
    milestones: tuple = ()


@dataclass(frozen=True)
class TriageTicket:
    """One needs-triage candidate: plain data from the store row. Pure."""

    project: str = ""
    repo: str = ""
    number: int = 0
    labels: tuple = ()
    priority: str = ""
    #: Whether an open ticket blocks this one: True and False decide,
    #: None reads as unreadable and fails closed.
    has_open_blocker: bool | None = False
    #: Whether the ticket has an open linked pull: True and False
    #: decide, None reads as unreadable and fails closed.
    has_open_pull: bool | None = False
    #: The ticket's milestone title, or None when it has none.
    milestone: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    #: The hold label this ticket is held under, resolved per project;
    #: empty reads as the caller's `hold_label`, else the default.
    hold: str = ""


@dataclass(frozen=True)
class PickResult:
    """One pass's self-release decision: releases and skips. Pure."""

    picked: tuple = ()
    skipped: tuple = ()


#: The triage-release settings the one resolver reads, derived from
#: the registry so a new `drive.triage_release.*` setting cannot
#: silently drop out of the resolver: the pass, `doctor` and the plan
#: preview share them, so the three never disagree about the layers.
TRIAGE_KEYS = tuple(key for key in settings.REGISTRY if key.startswith("drive.triage_release."))


def _reject_repo_layer(resolved, where) -> None:
    """Refuse a `drive.triage_release.*` key set where the pass never reads it.

    `resolved` is one repo-scoped settings load and `where` names its
    `[[repo]]` entry: a triage-release key with a REPO origin is a
    TriageReleaseError naming the entry and key, so a value the
    per-project pass would silently ignore fails closed instead.
    Plain mappings carry no origins and pass through: only a real
    settings load can mislayer a key.
    """
    values = getattr(resolved, "values", None)
    if not isinstance(values, dict):
        return
    for key in TRIAGE_KEYS:
        item = values.get(key)
        if item is not None and getattr(item, "origin", None) == settings.REPO:
            raise TriageReleaseError(
                f"{where}: {key} is set where the pass never reads it: "
                "move it to the host config or the ops root's shared tables"
            )


def resolve_config(resolved=None, root=None) -> TriageReleaseConfig:
    """The one resolver for the self-release configuration of one project.

    The same layers in the same order for every caller: the host
    config first, then the given project's ops root, so the ops
    root's shared tables win over the host and the pass, the plan
    preview and `doctor` all read what the pass would act on.
    `root=None` reads the host layer only. `resolved` is an
    already-loaded settings object for those layers (None resolves it
    here, positionally or by keyword); a `[[repo]]` entry setting one
    of the keys raises TriageReleaseError, since the pass resolves per
    project and never reads the repo layer. With a root the host and
    project tables are read once and every layer resolves from that
    one snapshot, so one pass never mixes tables from a concurrent
    edit. Raises TriageReleaseError naming the bad value; a broken
    settings file raises settings.SettingsError and an unusable path
    state raises paths.PathError.
    """
    if root is not None:
        host_table = settings.read_host()
        project_table = settings.read_project(root)
        project_name = settings.project_path(root)
        host_name = settings.host_config_path()
        for name in settings.entry_names(project_table, project_name):
            _reject_repo_layer(
                settings.resolve(
                    host=host_table,
                    project=project_table,
                    repo=name,
                    host_name=host_name,
                    project_name=project_name,
                ),
                f"[[repo]] {name!r}",
            )
        if resolved is None:
            resolved = settings.resolve(
                host=host_table,
                project=project_table,
                host_name=host_name,
                project_name=project_name,
            )
    elif resolved is None:
        resolved = settings.load(root=None)
    _reject_repo_layer(resolved, "settings")
    try:
        mapping = {key: resolved[key] for key in TRIAGE_KEYS}
    except (KeyError, TypeError) as err:
        raise TriageReleaseError(f"triage-release settings are unusable: {err}") from err
    return config_from_mapping(mapping)


def config_from_mapping(mapping) -> TriageReleaseConfig:
    """One resolved config from the host settings mapping. Pure reads.

    Raises TriageReleaseError naming the bad value, so the pass fails
    closed (exit 4) instead of releasing under a misread bound.
    """
    try:
        enabled = bool(mapping["drive.triage_release.enabled"])
        below = mapping["drive.triage_release.below"]
        per_pass = mapping["drive.triage_release.max_per_pass"]
        per_day = mapping["drive.triage_release.max_per_day"]
        milestones = parse_milestones(mapping["drive.triage_release.milestones"])
    except (KeyError, ValueError) as err:
        raise TriageReleaseError(f"triage-release settings are unusable: {err}") from err
    try:
        parse_below(below)
        _nonnegative_int(per_pass, "drive.triage_release.max_per_pass")
        _nonnegative_int(per_day, "drive.triage_release.max_per_day")
    except ValueError as err:
        raise TriageReleaseError(f"triage-release settings are unusable: {err}") from err
    return TriageReleaseConfig(
        enabled=enabled,
        below=below,
        max_per_pass=per_pass,
        max_per_day=per_day,
        milestones=milestones,
    )


def live_counts(live_total, total_cap) -> tuple:
    """`(live, cap)`: the fleet reading the release decides against. Pure.

    Anything unreadable (a bool, a non-integer, a negative live
    count, a non-positive cap) reads as `(None, None)`, so the caller
    fails that pass closed instead of releasing blind.
    """
    if isinstance(live_total, bool) or not isinstance(live_total, int) or live_total < 0:
        return None, None
    if isinstance(total_cap, bool) or not isinstance(total_cap, int) or total_cap < 1:
        return None, None
    return live_total, total_cap


def _day_known(used_today) -> bool:
    """Whether this UTC day's release count reads usable. Pure.

    The one day-count predicate: `pick`, `summary_line` and
    `summary_event` read through it, so the three never disagree
    about a bad count the way `live_counts` centralizes the fleet
    reading.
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
    """Why one ticket must not release on its own attributes, else None. Pure.

    Triage state, holds, blockers, pulls, design questions, priority
    and the milestone filter refuse with the cause named; pass-time
    gates (live count, daily bound) are judged by the caller.
    """
    labels = tuple(ticket.labels or ())
    if iface.NEEDS_TRIAGE not in labels:
        return "not awaiting triage (no needs-triage label)"
    label = held_label_for(ticket, hold_label)
    if label in labels:
        return f"carries hold label {label!r}, triage-release never releases it"
    if iface.NEEDS_DECISION in labels:
        return "carries needs-decision, triage-release never releases it"
    if iface.NEEDS_HARDWARE in labels:
        return "carries needs-hardware, triage-release never releases it"
    blocker = getattr(ticket, "has_open_blocker", None)
    if blocker is True:
        return "blocked by an open ticket, triage-release waits"
    if blocker is not False:
        return "blocker state unreadable, triage-release waits"
    pulls = getattr(ticket, "has_open_pull", None)
    if pulls is True:
        return "has an open pull request, triage-release waits"
    if pulls is not False:
        return "linked pulls unreadable, triage-release waits"
    for design_label in DESIGN_QUESTION_LABELS:
        if design_label in labels:
            return (
                f"carries design-question label {design_label!r}, triage-release never releases it"
            )
    priority = ticket.priority if isinstance(ticket.priority, str) else ""
    if priority not in iface.PRIORITIES:
        return "missing priority label, triage-release waits"
    allowed = config.milestones or ()
    if allowed:
        milestone = getattr(ticket, "milestone", None)
        if not isinstance(milestone, str) or not milestone:
            return f"has no milestone, triage-release milestones name ({', '.join(allowed)})"
        if milestone not in allowed:
            return (
                f"milestone {milestone!r} not in triage-release milestones ({', '.join(allowed)})"
            )
    return None


def _sort_key(ticket):
    """Highest priority first, then oldest first. Pure.

    The rank reads through the shared `tracker.priority_rank`, so the
    release order agrees with the dispatch sort; within a rank the
    oldest ticket (by creation, falling back to last update) releases
    first, and unreadable times sort last, failing safe.
    """
    rank = iface.priority_rank(ticket.priority if isinstance(ticket.priority, str) else "")
    created = getattr(ticket, "created_at", 0.0)
    if isinstance(created, bool) or not isinstance(created, (int, float)) or created <= 0:
        updated = getattr(ticket, "updated_at", 0.0)
        if isinstance(updated, bool) or not isinstance(updated, (int, float)) or updated <= 0:
            moment = float("inf")
        else:
            moment = updated
    else:
        moment = created
    return (-rank, moment, str(getattr(ticket, "repo", "")), int(getattr(ticket, "number", 0) or 0))


def pick(
    tickets,
    *,
    config,
    live_total,
    total_cap,
    used_today=0,
    hold_label=None,
) -> PickResult:
    """The pass's self-release decision over waiting tickets. Pure.

    The fleet releases only while it is idle: `live_total` live
    agents below `config.below` and below `total_cap`, the host cap.
    Each release counts as one more live agent for the rest of the
    pick, so the fleet never releases past the room it saw. `used_today`
    counts this UTC day's releases against `config.max_per_day`
    (zero means no daily cap). An unreadable `used_today` (a bool, a
    non-integer or a negative count) fails closed like an unreadable
    live count: every ticket skips naming the day count. Order is
    highest priority first, then oldest first; at most
    `config.max_per_pass` releases (zero releases nothing).
    """
    live, cap = live_counts(live_total, total_cap)
    day_unknown = not _day_known(used_today)
    if config.max_per_day > 0 and not day_unknown:
        remaining = max(0, config.max_per_day - used_today)
    else:
        remaining = None
    ordered = sorted(tickets or (), key=_sort_key)
    picked: list = []
    skipped: list = []
    effective = live

    def skip(ticket, reason):
        skipped.append((ticket, reason))

    for ticket in ordered:
        if not config.enabled:
            skip(ticket, "triage-release disabled, waiting for the maintainer")
            continue
        if live is None or cap is None:
            if not isinstance(live_total, int) or isinstance(live_total, bool):
                skip(ticket, "agent count unreadable, triage-release waits")
            else:
                skip(ticket, "host agent cap unreadable, triage-release waits")
            continue
        if day_unknown:
            skip(ticket, "day count unreadable, triage-release waits")
            continue
        if effective >= config.below:
            skip(
                ticket,
                f"fleet at {effective} live agents, triage-release acts below {config.below}",
            )
            continue
        if effective >= cap:
            skip(
                ticket,
                f"host at its agent cap ({effective} of {cap}), triage-release waits for room",
            )
            continue
        if remaining is not None and remaining <= 0:
            skip(ticket, f"daily bound exhausted (used {used_today} of {config.max_per_day})")
            continue
        reason = static_reason(ticket, config, hold_label=hold_label)
        if reason is not None:
            skip(ticket, reason)
            continue
        if config.max_per_pass <= 0:
            skip(ticket, "per-pass bound is zero, triage-release releases nothing")
            continue
        if len(picked) >= config.max_per_pass:
            skip(ticket, f"per-pass bound reached ({config.max_per_pass})")
            continue
        picked.append(ticket)
        effective += 1
        if remaining is not None:
            remaining -= 1
    return PickResult(picked=tuple(picked), skipped=tuple(skipped))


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
    if "triage-release disabled" in reason:
        return "disabled"
    if "agent count unreadable" in reason:
        return "agent-unknown"
    if "agent cap unreadable" in reason:
        return "cap-unknown"
    if "day count unreadable" in reason:
        return "day-unknown"
    if "acts below" in reason:
        return "at-capacity"
    if "at its agent cap" in reason:
        return "host-full"
    if "daily bound" in reason:
        return "daily-bound"
    if "per-pass bound" in reason:
        return "per-pass-bound"
    if "no needs-triage label" in reason:
        return "not-awaiting-triage"
    if "hold label" in reason:
        return "held"
    if "needs-decision" in reason:
        return "needs-decision"
    if "needs-hardware" in reason:
        return "needs-hardware"
    if "open pull request" in reason:
        return "open-pull"
    if "linked pulls unreadable" in reason:
        return "pulls-unknown"
    if "open ticket" in reason:
        return "blocked"
    if "blocker state unreadable" in reason:
        return "blocker-unknown"
    if "design-question label" in reason:
        return "design-question"
    if "missing priority" in reason:
        return "missing-priority"
    if "has no milestone" in reason:
        return "milestone-missing"
    if "milestone" in reason:
        return "milestone"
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


def summary_line(found, *, live_total, total_cap, config, used_today, preview=False) -> str:
    """The one line every pass logs for its self-release decision. Pure.

    Waiting, released (or would-release in a preview), the skip
    counts per bucket, the live count with the threshold and the cap,
    and the daily bound with its used count, so a pass that releases
    nothing still explains itself in one line.
    """
    counts = skip_counts(found)
    waiting = len(found.picked or ()) + len(found.skipped or ())
    released = len(found.picked or ())
    if counts:
        ordered = sorted(counts, key=lambda bucket: (-counts[bucket], bucket))
        skipped = "skipped=" + ",".join(f"{bucket}:{counts[bucket]}" for bucket in ordered)
    else:
        skipped = "skipped=-"
    live, cap = live_counts(live_total, total_cap)
    live_text = "-" if live is None else str(live)
    cap_text = "-" if cap is None else str(cap)
    day_ok = _day_known(used_today)
    used_text = str(used_today) if day_ok else "-"
    if config.max_per_day > 0:
        daily = f"daily={used_text}/{config.max_per_day}"
    else:
        daily = f"daily={used_text}/off"
    verb = "would-release" if preview else "released"
    head = "triage-release: preview:" if preview else "triage-release: summary:"
    return (
        f"{head} waiting={waiting} {verb}={released} {skipped} "
        f"live={live_text} below={config.below} cap={cap_text} {daily}"
    )


def summary_event(found, *, live_total, total_cap, config, used_today, released, at) -> dict:
    """One decision as a journal row: counts the doctor streak reads. Pure.

    JSON-safe plain data: the release count, the waiting total, the
    skip counts per bucket, the live count with the threshold and the
    host cap, the daily bound with its used count and the top bucket,
    stamped with the pass clock `at`.
    """
    live, cap = live_counts(live_total, total_cap)
    counts = skip_counts(found)
    waiting = len(found.picked or ()) + len(found.skipped or ())
    day_ok = _day_known(used_today)
    return {
        "event": SUMMARY_EVENT,
        "at": at,
        "released": int(released),
        "waiting": waiting,
        "skipped": counts,
        "live": -1 if live is None else live,
        "below": config.below,
        "host_cap": -1 if cap is None else cap,
        "used": used_today if day_ok else -1,
        "daily_cap": config.max_per_day,
        "top": top_category(counts),
    }


def release_comment_text(live_total, below) -> str:
    """The comment a release posts: the live count it decided on. Pure.

    A bad reading releases nothing extra: it counts none.
    """
    live = live_total if isinstance(live_total, int) and not isinstance(live_total, bool) else 0
    line = below if isinstance(below, int) and not isinstance(below, bool) else 0
    return f"{RELEASE_PREFIX} with {max(0, live)} live agents (acts below {max(0, line)})"


def release(tracker, repo, number, *, live_total=0, below=0) -> str:
    """Release one waiting ticket through the tracker: comment, then unlabel. Impure.

    Posts the rule comment (once: a re-run that finds any release
    comment skips the post) and removes the `needs-triage` label
    through the tracker interface. A ticket that no longer carries
    the label reads `"already-released"` and writes nothing, so a
    re-run converges. Tracker failures raise for the caller, which
    warns and continues with the next ticket.
    """
    item = tracker.item(repo, number)
    labels = getattr(item, "labels", None) or ()
    if iface.NEEDS_TRIAGE not in labels:
        return "already-released"
    bodies = tracker.comments(repo, number)
    existing = tuple(bodies) if bodies is not None else ()
    if not any(isinstance(body, str) and body.startswith(RELEASE_PREFIX) for body in existing):
        tracker.comment(repo, number, release_comment_text(live_total, below))
    tracker.remove_label(repo, number, iface.NEEDS_TRIAGE)
    return "released"


def read_used(path, today) -> int:
    """This UTC day's release count: 0 with no file or another day. Pure read.

    Raises TriageReleaseError naming the path when the file is present
    but unreadable or corrupt, so the pass fails closed instead of
    releasing past a day bound it cannot read.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            record = json.load(handle)
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as err:
        raise TriageReleaseError(f"triage-release day count {path} is unreadable: {err}") from err
    if not isinstance(record, dict) or record.get("day") != today:
        return 0
    used = record.get("used", 0)
    if isinstance(used, bool) or not isinstance(used, int) or used < 0:
        raise TriageReleaseError(f"triage-release day count {path} is corrupt")
    return used


def record_release(path, today) -> int:
    """Count one release against today's bound, returning the new total. Impure.

    Raises TriageReleaseError naming the path when the standing count
    cannot be read, and OSError when the write fails, so the pass
    warns instead of silently overshooting the bound.
    """
    used = read_used(path, today)
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    payload = json.dumps({"day": today, "used": used + 1}, sort_keys=True) + "\n"
    paths.atomic_write_text(path, payload)
    return used + 1
