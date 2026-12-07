"""The drive's repo maps: short names to tracker repos, per project.

One fact, one place for the tracker repository behind a registry
entry's short ticket repo: each root resolves through the shared
`syncli.root_short_map`, and each project keeps its own entries, so
two projects naming the same short name for different tracker repos
never collapse onto the first project's repo. The dispatch pass and
the rename verb take these from here, never through the module that
launches and stops agents.
"""

from collections.abc import Mapping

from korapy import settings, syncli


def resolved_entries(resolved, root):
    """The already-resolved entries for one registry root. Pure.

    The one lookup for a pass's shared `resolved` map (`{root:
    {name: (tracker repo, operators)}}`): a root with no entry is a
    SettingsError naming the root, never a silent empty map or a bare
    KeyError, so the pass refuses with exit 4 instead of joining
    against a guess. Every reader of the shared map goes through
    here, so the four sites cannot drift apart again.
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
    """Per-project (prefix, hold_until_merged, fail_open, cap, caps). Pure lookup.

    The one resolver for a pass: the drive pass resolves once and
    threads the map into its gate params and the claiming pass, and
    the snapshot holds collector reads the prefixes through the same
    map, so a project setting never resolves twice two ways in one
    read. A project whose settings fail to load is left out of the
    map and reads as opted out: the same broken file already fails
    the pass through the quota settings the main loop resolves for
    that project, so this reader adds no second problem for the same
    file. `cap` is the `drive.area_cap` default and `caps` the
    `drive.area_caps` overrides; every override key must name an area
    under the prefix, else this raises SettingsError naming the
    project and key, so a misplaced override fails the pass instead
    of running silent. Without a prefix the lock is off and overrides
    read as no limits.
    """
    from korapy import eligibility

    configs = {}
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
            for label in caps:
                if not eligibility.area_paths([label], prefix=prefix):
                    raise settings.SettingsError(
                        f"{project.root}: drive.area_caps key {label!r} names no area "
                        f"under prefix {prefix!r}"
                    )
        else:
            caps = {}
        configs[project.name] = (
            prefix,
            resolved["drive.area_hold_until_merged"],
            resolved["drive.area_fail_open"],
            cap,
            caps,
        )
    return configs
