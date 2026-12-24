"""One pipeline stage per ticket for the snapshot `tickets` section.

The server decides, the browser draws: `decide` maps one ticket's
stored evidence to its stage, and `build_section` runs it over every
open ticket (plus tickets closed today) the board store holds. No
GitHub, no network, no service control here: the inputs are board
store rows, store claims, live worker-agent rows from the registry,
local review records and `Depends on` lines already carried in the
store's `extra`, plus linked pull requests relinked offline from the
stored pull-request rows. `gather` reads those inputs from the host;
`snapshot` owns calling it, like every other section reader.
"""

import datetime
import os
import re as _re

from korapy import reviewrecord

#: The pipeline stages, in pipeline order. The one owner of the
#: vocabulary; the UI word table reads through here. Rows sort by
#: (project, repo, number) instead: pipeline order first is unreadable
#: across projects.
STAGES = ("queued", "blocked", "working", "in review", "fixing", "shipping", "merged")

#: The terminal stages: rows there left the pipeline for the log and
#: read as closed everywhere. The one owner of the closed set; the
#: coordinator brief reads through it, so a new terminal stage never
#: splits the board count from the dashboard.
TERMINAL_STAGES = frozenset({"merged"})

#: Seconds in stage before a ticket reads as stuck, per stage. The one
#: owner of the stuck thresholds; the needs-you section reads through
#: this, and the UI shows the threshold as "usual under ...". Merged
#: rows never stick, so no entry here: a merged ticket left the
#: pipeline for the log.
STUCK_AFTER_S = {
    "queued": 24 * 3600,
    "blocked": 48 * 3600,
    "working": 8 * 3600,
    "in review": 2 * 3600,
    "fixing": 8 * 3600,
    "shipping": 4 * 3600,
}


def _finite_number(value):
    """`value` when it is a real number, else None.

    Stored stamps read as numbers; a hand-written zero or a broken
    stamp reads as unknown, never as the epoch.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value <= 0:
        return None
    return value


def link_pulls(pr_items):
    """`{(repo, number): pulls}` linked from stored pull-request rows.

    Pure. Each pull reads `{"number", "state", "updated_at"}`; only
    open and merged pulls link (a pull closed without merging is not
    merged, so readers see exactly what they saw with no pull at
    all, like the tracker's pulls index). Links parse the row's title
    and body the way the index does, same-repo refs only, so no
    second lookup and no GitHub call. The filing rule belongs to the
    tracker's `pulls_index`; this mirrors it for stored rows, and the
    `LinkPullsAgreement` tests pin the two to the same mapping on
    every shared case, so a later link-rule change fails loudly
    instead of splitting the dashboard stage from the drive verdict.
    """
    from korapy.github import gh

    linked = {}
    for item in pr_items:
        state = getattr(item, "state", "")
        if state not in ("open", "merged"):
            continue
        repo = getattr(item, "repo", "")
        text = f"{getattr(item, 'title', '') or ''}\n{getattr(item, 'body', '') or ''}"
        for linked_repo, number in gh.body_linked_issue_refs(text, repo):
            if linked_repo != repo:
                continue
            updated = getattr(item, "tracker_updated_at", 0)
            linked.setdefault((repo, number), []).append(
                {"number": getattr(item, "number", 0), "state": state, "updated_at": updated}
            )
    return linked


def _display_refs(blocked_by):
    """The stored `blocked_by` as a ref list for the row. Pure.

    A list rides through entry by entry, strings as written and
    anything else in its debug rendering, so the row shows what
    blocks instead of dropping it: a raw string (an unparseable
    entry the sync carried verbatim) reads as its own single ref,
    and any other shape (a hand-written mapping, number, or a
    non-string inside a mixed list) reads as its debug rendering,
    never as no refs. The gate blocks on those shapes, so the row
    must show something blocking instead of an empty list beside a
    `blocked` stage. Empty shapes read as no refs, like the gate.
    """
    if not blocked_by:
        return []
    if isinstance(blocked_by, str):
        return [blocked_by]
    if isinstance(blocked_by, (list, tuple)):
        return [ref if isinstance(ref, str) else repr(ref) for ref in blocked_by]
    return [repr(blocked_by)]


def _open_blockers(blocked_by, repo, states):
    """Whether any stored `blocked_by` ref still blocks. Pure.

    A same-repo ref blocks while its ticket is anything but closed
    (an unknown ticket reads as not found, also blocking, so a
    dependency the sync never stored never starts); a ref to another
    repository blocks whatever that ticket says; an unparseable entry
    blocks naming its text. Any other shape blocks too, exactly like
    the dispatch gate, so the stage and the gate never disagree.
    """
    if not blocked_by:
        return False
    if not isinstance(blocked_by, (list, tuple, str)):
        return True
    refs = _display_refs(blocked_by)
    for entry in refs:
        if entry.startswith("#"):
            name, sep, number = repo, "#", entry[1:]
        else:
            name, sep, number = entry.rpartition("#")
        if not sep or not name or not number.isdigit():
            return True
        if name != repo:
            return True
        if states.get((name, int(number))) != "closed":
            return True
    return False


def board_matches(board_status, *, state, open_pull, merged_pull, claimed):
    """Whether the board Status agrees with the stored evidence. Pure.

    The board column is people-owned free text matched by whole word,
    so unknown wording never accuses (`network` is not `work`,
    `renewed` is not `new`): only a review word with no open pull, a
    shipping word with no open pull, a done word with no merge or
    close, a claimed word with no claim or pull, and an available word
    beside a claim or an open pull read as drift. An empty column
    always matches. `shipped` stays a done word (it claims the merge
    happened); `ship` and `shipping` name work still afloat, so they
    read against the open pull instead.
    """
    words = set(_re.findall(r"[a-z0-9]+", str(board_status or "").lower()))
    if not words:
        return True
    if "review" in words or "reviews" in words:
        return open_pull is not None
    if words & {"ship", "shipping"}:
        return open_pull is not None
    if words & {"done", "merged", "merges", "shipped", "close", "closed"}:
        return state == "closed" or merged_pull is not None
    if words & {"claim", "claims", "claimed", "progress", "working", "work", "wip"}:
        return claimed or open_pull is not None or merged_pull is not None
    free = {"avail", "available", "todo", "triage", "backlog", "new", "open", "queued"}
    if words & free:
        return not claimed and open_pull is None and merged_pull is None and state == "open"
    return True


def _latest(records):
    """The newest review record: `all_records` returns oldest first."""
    return records[-1] if records else None


def live_worker_tickets(entries, maps) -> set:
    """`{(tracker repo, number)}` with a live worker agent. Pure.

    `entries` are `(registry entry dict, liveness state)` pairs as
    `registry.visible` returns them; `maps` is the per-project
    short-to-tracker maps `repomaps.production_repo_maps` builds.
    Only a `live` entry counts: stale, finished and gone entries read
    as no worker, so a claim a finished reviewer kept (or any orphaned
    claim between passes) never reads as work in progress. Only a
    non-reviewer role counts: a reviewer takeover is review evidence,
    never a worker row, so reviewer-only tickets fall back to queued.
    Keys resolve through `repomaps.project_tracker_key`, so a short
    repo spelling keys under its own tracker repo and an unknown or
    ambiguous short never matches a store row.
    """
    from korapy import registry, repomaps

    live = set()
    for entry, state in entries or ():
        if state != registry.LIVE:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("role") == reviewrecord.REVIEWER_ROLE:
            continue
        ticket = entry.get("ticket")
        if not isinstance(ticket, dict):
            continue
        repo = ticket.get("repo")
        number = ticket.get("number")
        if not isinstance(repo, str) or not repo:
            continue
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        project = ticket.get("project") or None
        live.add(repomaps.project_tracker_key(project, (repo, number), maps))
    return live


def _round(open_pull, merged_pull, claim, records):
    """The ticket's attempt number. Pure.

    Zero before any work (no pull, no record, no claim); otherwise
    one plus the fix rounds the reviews asked for, so the first
    review cycle reads 1, a fix sent back reads 2, and a reopened
    ticket keeps its round through its records.
    """
    if open_pull is None and merged_pull is None and not records and claim is None:
        return 0
    fixes = sum(1 for entry in records if reviewrecord.fix_wanted(entry))
    return 1 + fixes


def decide(
    *,
    repo,
    number,
    title="",
    project=None,
    state="open",
    blocked_by=None,
    states=None,
    open_pull=None,
    merged_pull=None,
    claim=None,
    live_worker=False,
    reviews=(),
    board_status=None,
    fetched_at=None,
    tracker_updated_at=None,
    wait=None,
):
    """One ticket's snapshot row from its stored evidence. Pure.

    `open_pull`/`merged_pull` are `{"number", "updated_at"}` mappings
    (or None); `claim` is `{"agent", "claimed_at"}` (or None);
    `live_worker` is whether a live worker agent holds this ticket
    (from `live_worker_tickets`); `reviews` the ticket's valid review
    records oldest first; `states` maps `(repo, number)` to the stored
    issue state for blocker resolution. `working` needs the claim
    plus the live worker: a stored claim with no live worker (a claim
    a finished reviewer kept, or any orphaned claim between passes)
    falls back to `queued`. A closed ticket reads `merged`: the store
    carries no close reason, so a ticket closed as not-planned or a
    duplicate reads the same as one closed as done, and the caller
    keeps only today's closed rows. `wait` is the drive's latest
    recorded wait reason for the ticket, or None.
    """
    records = list(reviews or ())
    states = states if isinstance(states, dict) else {}
    refs = _display_refs(blocked_by)
    if state == "closed":
        stage = "merged"
    elif merged_pull is not None:
        stage = "merged"
    elif _open_blockers(blocked_by, repo, states):
        stage = "blocked"
    elif open_pull is not None:
        latest = _latest(records)
        if latest is not None and reviewrecord.fix_wanted(latest):
            stage = "fixing"
        elif latest is not None:
            stage = "shipping"
        else:
            stage = "in review"
    elif claim is not None and live_worker:
        stage = "working"
    else:
        stage = "queued"
    pull = None
    open_updated = None
    if isinstance(open_pull, dict):
        pull = open_pull.get("number")
        open_updated = _finite_number(open_pull.get("updated_at"))
    merged_updated = None
    if isinstance(merged_pull, dict):
        merged_updated = _finite_number(merged_pull.get("updated_at"))
        if pull is None:
            pull = merged_pull.get("number")
    if stage == "merged":
        stamps = [
            _finite_number(tracker_updated_at),
            merged_updated,
        ]
        stamps = [stamp for stamp in stamps if stamp is not None]
        since = max(stamps) if stamps else None
    elif stage == "blocked":
        since = _finite_number(fetched_at)
    elif stage == "working":
        since = _finite_number(claim.get("claimed_at")) if isinstance(claim, dict) else None
    elif stage == "in review":
        since = open_updated
    elif stage in ("fixing", "shipping"):
        latest = _latest(records)
        since = _finite_number(latest.get("at")) if isinstance(latest, dict) else None
        if since is None:
            since = open_updated
    else:
        since = _finite_number(fetched_at)
    matches = board_matches(
        board_status,
        state=state,
        open_pull=open_pull,
        merged_pull=merged_pull,
        claimed=claim is not None,
    )
    return {
        "repo": repo,
        "number": number,
        "title": title or "",
        "project": project,
        "stage": stage,
        "round": _round(open_pull, merged_pull, claim, records),
        "blocked_by": refs,
        "pull": pull,
        "since": since,
        "wait": wait,
        "board_status": board_status if board_status is not None else None,
        "board_matches": matches,
    }


def _today(now):
    """The UTC calendar date of `now`, the merged-today cutoff."""
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date().isoformat()


def _updated_today(updated_at, now):
    """Whether a stamp falls on today's UTC date. Pure."""
    if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
        return False
    try:
        return datetime.datetime.fromtimestamp(
            updated_at, datetime.timezone.utc
        ).date().isoformat() == _today(now)
    except (OverflowError, OSError, ValueError):
        return False


def build_section(
    *,
    now,
    issues,
    pulls_by_ticket=None,
    claims=None,
    live_workers=None,
    record_lists=None,
    project_by_repo=None,
    waits=None,
):
    """The `tickets` section rows from plain data. Pure.

    `issues` are board store items (pull-request rows never appear:
    the store hides them from ticket reads, and linked pulls arrive
    through `pulls_by_ticket` instead). Open rows always list; closed
    rows list only when updated today, so yesterday's merges live in
    the log, not the pipeline. Every closed-today row reads `merged`,
    even with no merged pull: the store carries no close reason, so a
    duplicate closed today is indistinguishable from a done one. `claims` maps `(repo, number)` to
    `{"agent", "claimed_at"}`: one claim holds one ticket, so two
    agents on one ticket still give one row. `live_workers` is the
    `(repo, number)` set from `live_worker_tickets`: `working` needs
    the claim plus membership here, so a stored claim with no live
    worker falls back to `queued`. `record_lists` maps review records
    oldest first; `waits` maps `(repo, number)` to the drive's latest
    wait reason. Rows sort by `(project, repo, number)` so two tickets
    sharing a number in two repos stay two rows in a stable order.
    """
    pulls_by_ticket = pulls_by_ticket or {}
    claims = claims if isinstance(claims, dict) else {}
    try:
        live = set(live_workers or ())
    except TypeError:
        live = set()
    record_lists = record_lists if isinstance(record_lists, dict) else {}
    project_by_repo = project_by_repo if isinstance(project_by_repo, dict) else {}
    waits = waits if isinstance(waits, dict) else {}
    states = {}
    for issue in issues or ():
        states[(issue.repo, issue.number)] = issue.state
    rows = []
    for issue in issues or ():
        if issue.state != "open" and not _updated_today(issue.tracker_updated_at, now):
            continue
        extra = issue.extra if isinstance(issue.extra, dict) else {}
        linked = pulls_by_ticket.get((issue.repo, issue.number), ())
        open_pull = next((pull for pull in linked if pull.get("state") == "open"), None)
        merged_pull = next((pull for pull in linked if pull.get("state") == "merged"), None)
        rows.append(
            decide(
                repo=issue.repo,
                number=issue.number,
                title=issue.title,
                project=project_by_repo.get(issue.repo),
                state=issue.state,
                blocked_by=extra.get("blocked_by"),
                states=states,
                open_pull=open_pull,
                merged_pull=merged_pull,
                claim=claims.get((issue.repo, issue.number)),
                live_worker=(issue.repo, issue.number) in live,
                reviews=record_lists.get((issue.repo, issue.number), ()),
                board_status=extra.get("board_status"),
                fetched_at=issue.fetched_at,
                tracker_updated_at=issue.tracker_updated_at,
                wait=waits.get((issue.repo, issue.number)),
            )
        )
    rows.sort(key=lambda row: (row["project"] or "", row["repo"], row["number"]))
    return rows


def pipeline_counts(rows):
    """The pipeline counts from the built tickets rows. Pure.

    The one count behind Home: `snapshot.build` calls this once over
    the tickets rows, and the web dashboard and the terminal read the
    resulting object instead of counting rows themselves, so no client
    shows a count the server did not send. `total` counts every row
    per stage; `by_project` counts per project per stage, naming only
    rows with a real project name. A stage the rows never saw counts
    zero, never absent; an unknown stage counts nowhere. Keys follow
    `STAGES` pipeline order.
    """
    total = dict.fromkeys(STAGES, 0)
    by_project = {}
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        stage = row.get("stage")
        if stage not in total:
            continue
        total[stage] += 1
        project = row.get("project")
        if not isinstance(project, str) or not project:
            continue
        counts = by_project.get(project)
        if counts is None:
            counts = dict.fromkeys(STAGES, 0)
            by_project[project] = counts
        counts[stage] += 1
    return {"total": total, "by_project": by_project}


def gather(
    *,
    now,
    drive_view,
    store=None,
    project_by_repo=None,
    record_lists=None,
    sessions_root=None,
    live_workers=None,
    registry_view=None,
):
    """The `build_section` inputs from the host's local readers.

    `store` is a board store (None opens the host's and closes it
    before returning); a missing store file reads as no tickets,
    never an error, since tickets only exist after a sync writes
    them. `project_by_repo` maps tracker
    repos to project names (None resolves it from the registered
    projects through `repomaps.production_repo_maps`, so the section
    and the dispatch pass never disagree on who drives what).
    `record_lists` maps `(repo, number)` to review records (None
    reads them under each ticket's short session dir, through the
    same maps, so a bad project config reads no records, never
    fatal). `live_workers` is the `(repo, number)` set with a live
    worker agent (None reads it from the host registry through
    `live_worker_tickets`, so a stored claim with no live worker
    never reads as work in progress; an unreadable registry reads no
    live workers, never fatal). `registry_view` is the
    `registry.visible` rows that set derives from: the snapshot passes
    its own, so a ticket and its agent row never disagree on who is
    live (None reads them here, with the same unit trees). `drive_view` is the collected drive
    section (an unreadable drive reads no waits, never an error). A
    tracker repo two projects drive reads as the first project by
    name, so the section never double-counts it. Raises the store,
    settings or record error for the caller to file as the section
    error.
    """
    from korapy import board, projects, repomaps

    if store is None:
        if not os.path.exists(board.db_path()):
            return {"issues": []}
        with board.open_store() as owned:
            return gather(
                now=now,
                drive_view=drive_view,
                store=owned,
                project_by_repo=project_by_repo,
                record_lists=record_lists,
                sessions_root=sessions_root,
                live_workers=live_workers,
                registry_view=registry_view,
            )
    rows = store.poll_snapshot()
    issues = [row for row in rows if getattr(row, "kind", "issue") == "issue"]
    pr_rows = [row for row in rows if getattr(row, "kind", "") == "pr"]
    pulls_by_ticket = link_pulls(pr_rows)
    claims = {}
    for (repo, number), held in store.claims_all().items():
        claims[(repo, number)] = {
            "agent": held.agent,
            "claimed_at": held.claimed_at,
        }
    # One project load for the three joins below: the explicit-caller
    # paths still behave as before (an unresolvable registry raises
    # for the repo map, reads empty pairs for the records), so only
    # the repeated loads go, never the error shapes.
    registered: list = []
    maps: dict = {}
    loaded = False
    if project_by_repo is None:
        registered = projects.load_all()
        maps = repomaps.production_repo_maps(registered)
        project_by_repo = {}
        for project in registered:
            for tracker in maps.get(project.name, {}).values():
                project_by_repo.setdefault(tracker, project.name)
        loaded = True
    if record_lists is None or live_workers is None:
        if not loaded:
            try:
                registered = projects.load_all()
                maps = repomaps.production_repo_maps(registered)
            except Exception:  # noqa: BLE001 - without names nothing is attributable
                registered, maps = [], {}
    if record_lists is None:
        record_lists = {}
        pairs = [(short, tracker) for shorts in maps.values() for short, tracker in shorts.items()]
        # One spelling per tracker repo: the store keys thousands of
        # tickets by a handful of repos, so resolve each repo once
        # instead of re-walking the pairs per ticket.
        shorts: dict = {}
        # One session-tree listing: a ticket without a session dir
        # reads no records, so only listed `<short>-<number>` dirs are
        # ever opened instead of one failed read per ticket.
        from korapy import paths as paths_mod

        try:
            root = sessions_root if sessions_root is not None else paths_mod.sessions_dir()
            session_names = set(os.listdir(root))
        except OSError:
            session_names = set()
        for issue in issues:
            repo = issue.repo
            if repo not in shorts:
                try:
                    shorts[repo] = reviewrecord.local_repo(repo, pairs)
                except ValueError:
                    shorts[repo] = None
            short = shorts[repo]
            if short is None or f"{short}-{issue.number}" not in session_names:
                continue
            try:
                found = reviewrecord.all_records(short, issue.number, sessions_root)
            except Exception:  # noqa: BLE001 - one bad ticket reads no records, never fatal
                continue
            if found:
                record_lists[(issue.repo, issue.number)] = found
    if live_workers is None:
        try:
            from korapy import registry

            seen = registry_view
            if seen is None:
                seen = registry.visible(now, registry.config(), trees=registry.host_trees())
        except Exception:  # noqa: BLE001 - an unreadable registry reads no live workers
            live_workers = set()
        else:
            live_workers = live_worker_tickets(seen, maps)
    waits = {}
    if isinstance(drive_view, dict):
        for entry in drive_view.get("waits") or ():
            if not isinstance(entry, dict):
                continue
            ticket = entry.get("ticket")
            reason = entry.get("reason")
            if not (isinstance(ticket, str) and isinstance(reason, str)):
                continue
            name, sep, number = ticket.rpartition("#")
            if sep and name and number.isdigit():
                waits[(name, int(number))] = reason
    return {
        "issues": issues,
        "pulls_by_ticket": pulls_by_ticket,
        "claims": claims,
        "live_workers": live_workers,
        "record_lists": record_lists,
        "project_by_repo": project_by_repo,
        "waits": waits,
    }
