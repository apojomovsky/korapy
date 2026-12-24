"""The drive's repo maps: short names to tracker repos, per project.

One fact, one place for the tracker repository behind a registry
entry's short ticket repo: each root resolves through the shared
`syncli.root_short_map`, and each project keeps its own entries, so
two projects naming the same short name for different tracker repos
never collapse onto the first project's repo. The dispatch pass and
the rename verb take these from here, never through the module that
launches and stops agents.

The same holds for the production liveness inputs below: every
registry-to-store join goes through the maps above, and the claiming
pass and the board sweep both take the Status live set from
`production_status_live_keys`.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from korapy import registry, settings, syncli, units


def resolved_entries(resolved, root):
    """The already-resolved entries for one registry root. Pure.

    The one lookup for a pass's shared `resolved` map (`{root:
    {name: (tracker repo, operators)}}`): a root with no entry is a
    SettingsError naming the root, never a silent empty map or a bare
    KeyError, so the pass refuses with exit 4 instead of joining
    against a guess. Every reader of the shared map goes through
    here, so the sites cannot drift apart again.
    """
    try:
        return resolved[root]
    except KeyError:
        raise settings.SettingsError(
            f"{root}: no resolved [[repo]] entries for this root"
        ) from None


def production_repo_maps(registered, *, git=None, resolved=None):
    """`{project name: {short [[repo]] name: tracker repo}}` over the roots.

    The one resolver for the tracker repo behind a registry entry's
    short ticket repo: each root resolves through the shared
    `syncli.root_short_map`, and each project keeps its own entries,
    so two projects naming the same short name for different tracker
    repos never collapse onto the first project's repo.
    A configuration problem raises SettingsError, so the pass refuses
    with exit 4 instead of joining against a guess. `resolved` maps
    each registered root to its already-resolved `{name: (tracker
    repo, operators)}` entries: with it the pass shares its one
    resolution instead of resolving again (a root with no entry is a
    SettingsError, never a silent empty map); with none, the builder
    resolves its own. The CLI builds it once per pass and threads it
    into the admission live set, the stuck, finished and orphan
    builders and `run_pass`, so a `korapy.toml` edit between two of
    them cannot make two joins disagree, and each repo lacking an
    explicit `tracker.repo` shells git once per pass. `git` names the
    origin-lookup seam; None is the real runner. A builder given no
    map builds its own, which is the seam tests fake.
    """
    git = syncli.git if git is None else git
    maps = {}
    for project in registered:
        if resolved is None:
            shorts = syncli.root_short_map(project.root, git)
        else:
            entries = resolved_entries(resolved, project.root)
            shorts = {name: tracker_repo for name, (tracker_repo, _ops) in entries.items()}
        maps[project.name] = shorts
    return maps


def is_project_maps(mapping) -> bool:
    """Whether `mapping` is `{project: {short: tracker}}`, not a flat map."""
    return (
        isinstance(mapping, Mapping)
        and bool(mapping)
        and all(isinstance(value, Mapping) for value in mapping.values())
    )


def tracker_key(ticket, mapping):
    """The store key `(tracker repo, number)` for one registry ticket. Pure.

    A ticket the mapping knows takes its tracker repo; an unknown
    short name keeps itself, so entries from a removed project behave
    exactly as before (they never match a store row either way). Every
    registry-to-store join builds its keys through here, never a raw
    `(ticket, (claim.repo, claim.number))` comparison elsewhere.
    """
    repo, number = ticket
    return (mapping.get(repo, repo), number)


def project_tracker_key(project, ticket, mapping):
    """The store key for `ticket` under `project`'s own short map. Pure.

    `mapping` is the pass's per-project maps
    (`production_repo_maps`); a flat `{short: tracker}` map reads as
    the project-less fallback for callers that have no project. A
    ticket whose project the maps know takes that project's tracker
    repo, so two projects naming the same short name never key under
    each other's repo. A ticket with no project (or an unregistered
    one) takes the tracker only when every project naming the short
    agrees on it; an ambiguous short keeps itself, so it never
    matches a store row under a guessed repo. An unknown short name
    keeps itself, exactly as in `tracker_key`.
    """
    if is_project_maps(mapping):
        if project and project in mapping:
            return tracker_key(ticket, mapping[project])
        repo, _number = ticket
        trackers = {shorts[repo] for shorts in mapping.values() if repo in shorts}
        if len(trackers) == 1:
            return tracker_key(ticket, {repo: trackers.pop()})
        return tracker_key(ticket, {})
    if isinstance(mapping, Mapping):
        return tracker_key(ticket, mapping)
    return tracker_key(ticket, dict(mapping or ()))


def tracker_project(repo, maps):
    """The project driving tracker `repo`, or None. Pure.

    `maps` is the per-project short-to-tracker maps
    (`production_repo_maps`): the project whose entries name the
    tracker. Zero or ambiguous claimants read None, never a guess,
    so a repo shared across projects attributes to no project. A
    flat map names no project and always reads None.
    """
    if not isinstance(repo, str) or not repo:
        return None
    if not is_project_maps(maps):
        return None
    found = [name for name, shorts in maps.items() if repo in shorts.values()]
    return found[0] if len(found) == 1 else None


def area_configs_for(registered):
    """`(configs, errors)`: per-project area options plus per-project problems. Pure lookup.

    The one resolver for a pass: the drive pass resolves once and
    threads the map into its gate params and the claiming pass, and
    the snapshot holds collector reads the prefixes through the same
    map, so a project setting never resolves twice two ways in one
    read. `configs` maps each resolvable project to (prefix,
    hold_until_merged, fail_open, cap, caps); `errors` maps each
    misconfigured project to its message. A project whose settings
    fail to load is left out of both maps and reads as opted out:
    the same broken file already fails the pass through the quota
    settings the main loop resolves for that project, so this reader
    adds no second problem for the same file. `cap` is the
    `drive.area_cap` default and `caps` the `drive.area_caps`
    overrides; an override key naming no area under the prefix, and
    overrides without a prefix (where the lock is off and they would
    read as no limits), land in `errors` naming the project and key,
    so one project's misplaced override fails that project instead
    of poisoning every project or running silent. Callers gate and
    release fail-closed for errored projects and report each message.
    """
    from korapy import eligibility

    configs: dict = {}
    errors: dict = {}
    for project in registered:
        try:
            resolved = settings.load(root=project.root)
        except settings.SettingsError:
            continue
        prefix = resolved["drive.area_prefix"]
        cap = resolved["drive.area_cap"]
        caps = resolved["drive.area_caps"]
        if not isinstance(caps, dict):
            caps = {}
        else:
            caps = dict(caps)
        if prefix:
            bad = next(
                (label for label in caps if not eligibility.area_paths([label], prefix=prefix)),
                None,
            )
            if bad is not None:
                errors[project.name] = (
                    f"{project.root}: drive.area_caps key {bad!r} names no area "
                    f"under prefix {prefix!r}"
                )
                continue
        elif caps:
            errors[project.name] = (
                f"{project.root}: drive.area_caps sets limits without drive.area_prefix: "
                "the lock is off, so the overrides never apply"
            )
            continue
        else:
            caps = {}
        configs[project.name] = (
            prefix,
            resolved["drive.area_hold_until_merged"],
            resolved["drive.area_fail_open"],
            cap,
            caps,
        )
    return configs, errors


@dataclass(frozen=True)
class _HolderClaim:
    """The (repo, number, agent) `entry_for_claim` reads off a claim."""

    repo: str
    number: int
    agent: str


def _holder_claim(holder, repo, number) -> _HolderClaim:
    """The claim view for a bare holder id, for `entry_for_claim`."""
    return _HolderClaim(repo=repo, number=number, agent=holder or "")


def _entry_project(entry):
    """The project a registry entry's ticket names, or None. Pure."""
    ticket = entry.get("ticket") if isinstance(entry, Mapping) else None
    if isinstance(ticket, Mapping):
        return ticket.get("project") or None
    return None


def entry_for_claim(claim, *, agent_states, agent_tickets=None):
    """`(entry id, state, last_seen)` of the registry entry for this claim. Pure.

    The one resolver for which registry entry belongs to a claim, read
    by the stuck sweep, the finished-claims scan and the fix-round
    readiness: every one of them goes through here, never a second
    copy. A claim's holder is an opaque id the loop minted
    (`drive-<hash8>-<n>`); registry entries are keyed by unit name
    (`<prefix>-<repo>-<n>`, `-r<gen>` on later generations), so the
    holder id never names an entry. The link is the ticket:
    `agent_tickets` maps entry id to the claim's (repo, number) store
    key, built through the one short-to-tracker resolver, and the
    newest entry for the claim's ticket wins by last heartbeat (a
    relaunch heartbeats past the generation it replaced; a reviewer
    heartbeats past the worker it took over from). With no ticket
    index the holder id itself is the only key available: production
    always passes the index, so that fallback never fires outside
    tests. A ticket with no entry resolves to None.
    """
    states = agent_states or {}
    if agent_tickets is None:
        seen = states.get(claim.agent)
        if seen is None:
            return None
        return (claim.agent, seen[0], seen[1])
    newest = None
    for entry_id, ticket in agent_tickets.items():
        if ticket != (claim.repo, claim.number):
            continue
        seen = states.get(entry_id)
        if seen is None:
            continue
        if newest is None or seen[1] > newest[2]:
            newest = (entry_id, seen[0], seen[1])
    return newest


def status_live_keys(tickets, *, live_units=None, agent_states=None, agent_tickets=None):
    """The subset of ``tickets`` with a live agent, for the Status step.

    A ticket counts when a live unit works it, or its newest registry
    entry (resolved by ticket through ``entry_for_claim``, the same
    aliveness the orphan rule reads) is live or stale. The board step
    then derives Claimed only for these tickets, so a stale claim
    falls back to In review (open pull) or Available. Pure: every
    input is injected. A source left as None reads as nothing live
    from that source; every source left as None reads liveness itself
    as unknown (None), the way the sync holds every claim when
    liveness is unknown, so a caller with no inputs never
    mass-demotes on partial knowledge. Callers with inputs always
    pass ``live`` through: only an input-less caller holds
    ``live=None``.
    """
    if live_units is None and agent_states is None and agent_tickets is None:
        return None
    live = set(live_units or frozenset())
    found = {tuple(key) for key in tickets if tuple(key) in live}
    for key in tickets:
        pair = tuple(key)
        if pair in found:
            continue
        seen = entry_for_claim(
            _holder_claim("", pair[0], pair[1]),
            agent_states=agent_states,
            agent_tickets=agent_tickets,
        )
        if seen is not None and seen[1] in (registry.LIVE, registry.STALE):
            found.add(pair)
    return found


def _resolved_maps(registered, mapping, git):
    """The pass's maps when given, else ones built from `git`. The test seam."""
    if mapping is not None:
        return mapping
    return production_repo_maps(registered, git=git)


def production_stuck_inputs(registered, *, now, path=None, git=None, mapping=None):
    """`(agent_states, stale_s, agent_tickets)` from the registry for the stuck sweep.

    `agent_states` maps every visible agent id to (state, last_seen);
    an id with no entry reads as gone. `agent_tickets` maps every
    visible agent id naming a ticket to its store key: the ticket
    index `entry_for_claim` resolves holders through, since a claim's
    holder id never names its unit-name entry. Keys go through the
    one short-to-tracker resolver, so a short registry repo never
    misses its tracker-repo claim. `path` is the registry dir seam
    tests inject; production reads the host registry. `git` names the
    origin-lookup seam for entries without an explicit tracker repo;
    tests pass a fake, production the real runner. `mapping` is the
    pass's one per-project short-to-tracker map; with none, the
    builder resolves its own. Each entry keys under the project its
    ticket names, so two projects sharing a short name keep their own
    tracker repos. Raises SettingsError for bad registry or project
    settings.
    """
    cfg = registry.config()
    mapping = _resolved_maps(registered, mapping, syncli.git if git is None else git)
    states = {}
    tickets = {}
    for entry, state in registry.visible(now, cfg, path):
        last = entry.get("last_seen") or entry.get("started_at") or 0
        states[entry["id"]] = (state, float(last))
        ticket = registry.ticket_of(entry)
        if ticket is not None:
            tickets[entry["id"]] = project_tracker_key(_entry_project(entry), ticket, mapping)
    return states, cfg["stale_s"], tickets


def production_orphan_inputs(registered, *, now, path=None, git=None, mapping=None):
    """`(present_agents, live_units, gone_s)` from the registry and units.

    `present_agents` is every agent id with a live or stale registry
    entry; `live_units` is every (repo, number) with a live unit under
    any registered prefix, as store keys through the one
    short-to-tracker resolver, so the orphan and stuck checks join
    them straight to claimed rows; `gone_s` is the registry setting
    of the same name, the single resolver for it. `path` is the
    registry dir seam tests inject; `git` names the origin-lookup
    seam for entries without an explicit tracker repo. `mapping` is
    the pass's one per-project short-to-tracker map; with none, the
    builder resolves its own. Each project's units key under that
    project, so two projects sharing a short name keep their own
    tracker repos. Raises the settings error when the registry or
    project settings are bad, and `units.Unreachable` when a unit
    listing fails.
    """
    cfg = registry.config()
    mapping = _resolved_maps(registered, mapping, syncli.git if git is None else git)
    present = {
        entry["id"]
        for entry, state in registry.visible(now, cfg, path)
        if state in (registry.LIVE, registry.STALE)
    }
    live = set()
    for project in registered:
        listed = units.list_units(project.unit_prefix, run=units.default_run)
        for ticket in units.live_tickets(project.unit_prefix, listed):
            live.add(project_tracker_key(project.name, ticket, mapping))
    return present, live, cfg["gone_s"]


def degraded_live_units(registered, *, now, path=None, mapping=None, git=None, read_orphans=None):
    """`(live_units, problem)`: the live units, a dead listing read as none live.

    The one resolver for the dead-unit-listing degradation, shared by
    the input builder of `drive --plan` and `korapy why`
    (`drive.production_plan_inputs`) and the Status live set of the
    claiming pass and the board sweep
    (`production_status_live_keys`): when the service manager is
    unreachable no unit reads as live, `problem` is the
    `units.Unreachable` that says why, and the caller keeps its
    registry inputs and words its own note. `problem` is None on a
    healthy read. `read_orphans` is the `production_orphan_inputs`
    seam (None is the real builder); `path`, `mapping` and `git` pass
    through to it. Raises the settings error when the registry or
    project settings are bad: that is no outage, and never degrades.
    """
    read = production_orphan_inputs if read_orphans is None else read_orphans
    try:
        _, live_units, _ = read(registered, now=now, path=path, git=git, mapping=mapping)
    except units.Unreachable as problem:
        return frozenset(), problem
    return live_units, None


def production_status_live_keys(
    registered,
    claims,
    *,
    now,
    path=None,
    mapping=None,
    git=None,
    agent_states=None,
    agent_tickets=None,
    read_orphans=None,
):
    """`(live, note)`: the Status live set, degraded per source.

    The one resolver for which claims are live when Status is derived,
    read by the board sweep and the claiming pass: the live units
    plus the registry ticket index feed `status_live_keys` over
    `claims`, every repo a store key through the one short-to-tracker
    map, resolved once and threaded into both input builders. A dead
    unit listing degrades to no live units while the registry inputs
    survive (with a note naming the cause) through
    `degraded_live_units`, the degradation `drive --plan` and `korapy
    why` read too. `agent_states` and `agent_tickets` are the registry
    inputs a caller already read (the claiming pass reads them once
    per pass); with neither, both are read here. `read_orphans` is
    the `degraded_live_units` seam. `path` is the registry
    dir seam tests inject; production reads the host registry. `git` names the origin-lookup
    seam for entries without an explicit tracker repo; `mapping` is
    the caller's one per-project short-to-tracker map, built when none
    is given. Raises the settings error when the registry or project
    settings are bad: liveness itself is unknown then, and the caller
    holds every claim instead of demoting on partial knowledge.
    """
    if agent_states is None and agent_tickets is None:
        mapping = _resolved_maps(registered, mapping, syncli.git if git is None else git)
        agent_states, _, agent_tickets = production_stuck_inputs(
            registered, now=now, path=path, mapping=mapping
        )
    live_units, problem = degraded_live_units(
        registered, now=now, path=path, mapping=mapping, git=git, read_orphans=read_orphans
    )
    note = (
        None
        if problem is None
        else f"cannot read live units, liveness reads from the registry ({problem})"
    )
    return (
        status_live_keys(
            claims,
            live_units=live_units,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
        ),
        note,
    )
