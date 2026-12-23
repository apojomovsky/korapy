"""`korapy snapshot`: one read-only view of the host.

Composes what already exists and adds no new state, except the
lightweight tree-CPU watermark the snapshot stamps on the registry
entries it already loaded (see `registry.record_tree_cpu`): the next
sample judges advancing CPU from it. Every section is read
independently, so one unreadable section errors while the rest still
print. Exits 0 when the document printed (even with section errors),
3 when nothing at all could be read, 4 on a usage or settings error.
No GitHub, no network, no service control in this module.
"""

import argparse
import json
import math
import os
import shutil
import socket
import sys
import time
from collections.abc import Mapping

OK, UNREACHABLE, USAGE = 0, 3, 4

#: The document schema version, printed as `schema_version`. Version 2 adds
#: the agent `profile` row field: the profile name recorded at launch.
#: Rows from before profile records display `default`: the cutover
#: resolves them as the default profile for display only. Version 3 adds
#: the host facts on `resources.pressure` (`ncpu`, `load_1min`,
#: `mem_total_mb`, `mem_available_mb`): the denominators the dashboard
#: gauges share with the load and memory ratios, null when unreadable.
#: Version 4 adds the dashboard data panels: per-agent `derived`,
#: `idle_s` and `doing` row fields, honest quota `source`/`read_failed`/
#: `error_trimmed` per provider, the `attention` and `plan` sections,
#: and the fleet header's `tz_offset_s`/`now_iso` local-time facts.
#: Version 5 adds the `holds` section: the paused/frozen loop with
#: its reason and start, the open tickets wearing the hold label, and
#: the claim-held area locks.
#: Version 6 adds the `tickets` section: one pipeline stage per open
#: ticket (plus tickets closed today) from the board store and local
#: records only.
#: The `github` request-budget section joined version 6 additively
#: (no bump): the last recorded rate-limit reading per bucket plus
#: the pacer cooldown.
#: Version 7 adds the `needs_you` section: what needs the maintainer across
#: every registered project, plus the one-sentence verdict.
#: Version 7 adds the `held_attention` rows to `attention`: the open
#: held tickets carrying priority `high` and the tickets idle past
#: `board.hold_max_age_s`, from the store's labels.
#: Version 8 adds the `limits` section: the Limits view's verdict
#: chips and one "so what" sentence per metered card, derived from
#: the snapshot's own sections by `korapy.limits`.
#: Version 9 adds the `projects` section: per-project tracker mode
#: for the Tickets swim lanes.
#: Version 10 adds the agent `command` and `command_age_s` row fields:
#: the command a live, busy unit is blocked on and its age in seconds,
#: null when the unit is idle, dead or unread. A busy row reads its
#: command as `doing` instead of `stalled`, so a long suite shows what
#: it runs and for how long.
#: Version 11 adds the agent `status` word: the one server-decided
#: status per row (`dashboard.agent_status`), read verbatim by the web
#: pane, Home and Tickets views and the TUI, so no client classifies.
#: Version 12 adds the `pipeline` section: the pipeline counts
#: (`queued`, `blocked`, `working`, `in review`, `fixing`,
#: `shipping`, `merged`) as one object, computed once by
#: `tickets.pipeline_counts` over the tickets rows, in total and per
#: project, so the web dashboard and the terminal read the same field
#: instead of counting rows themselves. Decision items in `needs_you`
#: carry `options` (a list of `{number, text, recommended}` from the
#: one `needsyou.parse_options` parser over the body; the parser also
#: reads comment bodies for callers that pass them, but the snapshot
#: stays offline and reads the body only)
#: and `options_problems` naming the block's data problems.
#: Version 13 adds the agent starter (`started_by`: `loop`,
#: `coordinator` or `hand`, absent when the entry predates it), the
#: screen-safe `activity` phrase (`dashboard.activity` over `doing`),
#: the `typical_s`/`long` long-runner verdict over the registry's
#: ended runs, and the `agents_summary` counts per role and per
#: status, computed once by `dashboard.agents_summary`
#: over the rows so both dashboards read the same field instead of
#: counting rows themselves. The `long` running-long tally joined
#: `agents_summary` additively (no bump): the count of running and
#: quiet rows the server marked long, so the header reads the tally,
#: with a live-row count backstop on snapshots from before it.
#: `doing` stays in the row payload (raw, for API
#: consumers) but no shipped dashboard renders it: the web list, the
#: web agent pane and terminal screens all read `activity` and never
#: print a raw command line.
#: Version 14 adds the ticket `labels` on decision items in
#: `needs_you` (the tracker's label names in row order, so the
#: terminal's answer flow can show the risky-label confirm screen
#: before sending instead of failing the send after it).
#: Version 15 tiers the agent `doing` line: the fresh heartbeat note
#: wins, then the ticket sentence (`stage`, `round`, open `pull`,
#: check state and the live reviewer through `dashboard.agent_state`),
#: then the humanized busy command (never raw argv), with
#: `doing_source` naming the tier the line leads with (`note`,
#: `ticket`, `command`, `unknown`).
#: Version 16 adds the `merge_refusals` rows to `attention`: one row
#: per PR refused longer than `merge.refusal_max_age_s` (default 3600
#: seconds), each naming its ref, the refusing row and its age.
#: Version 17 adds the `ship_gave_up` rows to `attention`: one row
#: per ticket branch whose suite failed twice, each naming its ref,
#: ticket, branch, failed tests, log path, age and retry verdict.
#: The drive section's `branch_readings` map joined additively
#: (no bump): the last journaled per-repo default-branch words
#: (`drivestate.drive_status` over the pass's `branch_readings`
#: event) for the TUI status segment, {} when the gate never ran.
#: Version 18 adds the `ui_reviews` rows to `attention`: one row
#: per `tui`-scoped ticket whose latest approving review head has
#: no UI approval, each naming its ref and the head it waits for.
SCHEMA_VERSION = 18

#: Sections whose `{"error"}` body marks the server degraded.
#: The one owner of the section names; `serve` reads through this.
#: `agents_summary` is the computed roll-up, not a collected section:
#: it counts the built agent rows once (`dashboard.agents_summary`,
#: so both dashboards read its field instead of counting rows), and
#: mirrors the agents error body when the rows never built, like
#: `pipeline` mirrors the tickets one.
ERROR_SECTIONS = (
    "agents",
    "agents_summary",
    "quota",
    "capacity",
    "resources",
    "disk",
    "drive",
    "tickets",
    "pipeline",
    "projects",
    "needs_you",
)

#: Panel sections that never degrade the server: they read their own
#: `{"state"}` (`ready`, `unknown` or `error`) instead of the section
#: `{"error"}` body, so a missing source reads `unknown`, never a
#: failed section. `github` likewise never errors: with no reading
#: recorded both buckets read as None ("no reading yet"). `limits`
#: likewise never errors: an unreadable source reads as no sentence
#: and no chip, while each card renders its own data-problem note.
#: The one owner of the panel names; the docs gate reads through
#: this with `ERROR_SECTIONS`.
PANEL_SECTIONS = ("attention", "plan", "github", "holds", "limits")


def _err(text):
    print(f"korapy snapshot: {text}", file=sys.stderr)


def error_text(exc):
    """`str(exc)`, or `repr(exc)` when the message is empty."""
    text = str(exc)
    return text if text else repr(exc)


def is_error_section(value):
    """Whether a built section is a `{"error": ...}` failure body."""
    return isinstance(value, dict) and set(value) == {"error"}


def _section_error(exc):
    """A failed section: `{"error": text}`, never an empty message."""
    return {"error": error_text(exc)}


def _tracker_key(entry, repo_maps):
    """The tracker `(repo, number)` key for one registry entry, or None (pure).

    The one resolver for the registry-to-store join: the board title
    and the ticket-context lookups both read through it, so a short
    repo spelling keys under the same tracker repo everywhere.
    """
    from korapy import registry, repomaps

    if not isinstance(entry, dict):
        return None
    held = registry.ticket_of(entry)
    if held is None:
        return None
    ticket = entry.get("ticket")
    project = ticket.get("project") if isinstance(ticket, dict) else None
    return repomaps.project_tracker_key(project or None, held, repo_maps)


def _ticket_index(ticket_rows, repo_maps):
    """`{tracker key: ticket row}` for the agent-row join (pure).

    `ticket_rows` are the built `tickets` section rows; keys resolve
    through `_tracker_key`'s spelling, so agent and ticket rows join
    under the same key. Anything unreadable reads as no row, never a
    guess: without a row the agent reads heartbeat-only, as before.
    """
    index = {}
    if not isinstance(ticket_rows, (list, tuple)):
        return index
    for row in ticket_rows:
        if not isinstance(row, dict):
            continue
        key = _tracker_key({"ticket": row}, repo_maps)
        if key is not None:
            index[key] = row
    return index


def _reviewer_keys(registry_view, repo_maps):
    """The tracker keys holding a live reviewer (pure).

    One scan of the registry view beside the agent rows: a live
    reviewer entry on a ticket marks the ticket reviewed-live, so the
    worker's sentence can say `reviewer running`. Anything
    unreadable marks nothing, never a guess.
    """
    from korapy import reviewrecord

    keys = set()
    if not isinstance(registry_view, (list, tuple)):
        return keys
    for item in registry_view:
        if not (isinstance(item, (list, tuple)) and len(item) == 2):
            continue
        entry, state = item
        if state != "live" or not isinstance(entry, dict):
            continue
        if entry.get("role") != reviewrecord.REVIEWER_ROLE:
            continue
        key = _tracker_key(entry, repo_maps)
        if key is not None:
            keys.add(key)
    return keys


def _failed_keys(collected, agent_keys):
    """The agent tracker keys with recorded check failures (pure).

    `collected` is the needs-you gather result; its `failed_checks`
    map names tracker keys (empty until a host writer records check
    state). Only keys the agent rows actually hold count, so a stale
    failure record never paints a ticket with no agent on it.
    """
    if not isinstance(collected, dict):
        return set()
    failed = collected.get("failed_checks")
    if not isinstance(failed, dict):
        return set()
    return {key for key in agent_keys if key in failed}


def _row_title(entry, board_titles, repo_maps):
    """The board title for one agent row, or None (pure).

    `board_titles` maps `(tracker repo, number)` to titles and
    `repo_maps` is the per-project short-to-tracker maps: the store key
    builds through the one resolver `_tracker_key`, never a raw
    `(repo, number)` comparison, so a short repo never guesses its
    tracker spelling. Anything unreadable (no board, no ticket, no row
    for the key, a non-string title) reads None, never a guess: an
    agent on an unknown ticket carries a null title.
    """
    if not isinstance(board_titles, dict):
        return None
    title = board_titles.get(_tracker_key(entry, repo_maps))
    return title if isinstance(title, str) else None


def _live_command(entry, state, trees, host, now, stale_s=None):
    """The `registry.busy_command` fact for one agent row, or None (pure).

    Only a live row from a same-host entry with a live unit reading
    counts: without a tree the row reads heartbeat-only, exactly as
    before, and a finished or stale row never carries a command even
    when its unit still has a busy child. Any unreadable stamp reads no
    command, never a guess. When ``stale_s`` is a positive number of
    seconds, a CPU sample older than the window never counts, so one
    row after a manager gap never mistakes old burn for fresh work.
    """
    from korapy import registry

    if state != "live":
        return None
    if not isinstance(trees, dict) or host is None:
        return None
    if not isinstance(entry, dict) or entry.get("host") != host:
        return None
    tree = trees.get(entry.get("id"))
    if not isinstance(tree, dict) or not tree.get("alive"):
        return None
    last = entry.get("last_seen")
    if isinstance(last, bool) or not isinstance(last, (int, float)):
        last = entry.get("started_at")
    if isinstance(last, bool) or not isinstance(last, (int, float)):
        return None
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return None
    return registry.busy_command(
        tree.get("procs"), now - last, registry.prev_cpu_sample(entry), now, stale_s
    )


def _quiet_after_s(stale_s):
    """The bound the status word reads, else the registry default (pure).

    The one fallback for the quiet bound: `registry.default_config`
    owns the default, and every row resolves through it, so tuning
    `registry.stale_s` moves the server word together with the stamped
    header. An unusable bound (missing, non-numeric, non-positive,
    non-finite) reads as the default, never as no bound, judged by
    `registry.usable_bound` (the one owner, shared with the watermark
    judge).
    """
    from korapy import registry

    if not registry.usable_bound(stale_s):
        return registry.default_config()["stale_s"]
    return stale_s


def _tree_live(entry, trees, host):
    """True when the entry's same-host unit reads live, False when dead, None unknown (pure).

    The unit proof behind the row's status word: only the manager
    listing behind `trees` proves a unit live, and only for an entry
    from this host. Anything else (no table, a foreign entry, an id the
    table never saw, an unreadable flag) reads as unproven, never as
    live, so an unproven row keeps its old word.
    """
    if not isinstance(trees, dict) or host is None or not isinstance(entry, dict):
        return None
    if entry.get("host") != host:
        return None
    tree = trees.get(entry.get("id"))
    if not isinstance(tree, dict):
        return None
    alive = tree.get("alive")
    if alive is True:
        return True
    if alive is False:
        return False
    return None


def _ended_runs(registry_view):
    """`[(project, role, duration_s, ended_at)]` of ended runs, oldest first (pure).

    One entry per registry entry that recorded both stamps with a
    positive span: the histories the long-runner verdict reads. Runs
    with unreadable or non-positive spans never judge a live one.
    Only the newest `dashboard.LONG_RUN_HISTORY` runs per
    `(project, role)` group are kept, so old regimes never judge a
    live run while a busy group can never evict a quiet one; the cap
    itself stays owned by `dashboard`, and this collector only reads
    it. The verdict slices each group again, so this cap only bounds
    the histories, never the verdict.
    """
    from korapy import dashboard

    runs = []
    for entry, _state in registry_view or ():
        if not isinstance(entry, dict):
            continue
        started = entry.get("started_at")
        ended = entry.get("ended_at")
        if (
            isinstance(started, bool)
            or not isinstance(started, (int, float))
            or not math.isfinite(started)
            or isinstance(ended, bool)
            or not isinstance(ended, (int, float))
            or not math.isfinite(ended)
        ):
            continue
        duration = float(ended) - float(started)
        if duration <= 0:
            continue
        ticket = entry.get("ticket")
        project = ticket.get("project") if isinstance(ticket, dict) else None
        runs.append((project, entry.get("role"), duration, float(ended)))
    runs.sort(key=lambda run: run[3])
    capped = []
    by_group = {}
    for run in runs:
        by_group.setdefault((run[0], run[1]), []).append(run)
    for group_runs in by_group.values():
        capped.extend(group_runs[-dashboard.LONG_RUN_HISTORY :])
    capped.sort(key=lambda run: run[3])
    return capped


def _agent_row(
    entry,
    state,
    now=None,
    *,
    board_titles=None,
    repo_maps=None,
    trees=None,
    host=None,
    quiet_after_s=None,
    histories=(),
    unit_live=None,
    ticket_by_key=None,
    reviewer_keys=(),
    failed_keys=(),
    unpushed=None,
    transcript_age_s=None,
):
    """One agent row from a registry entry and its status (pure).

    Fields missing on the entry read as null, never absent, except the
    profile (entries from before profile records display `default`)
    and the starter: `started_by` reads the recorded starter and stays
    absent when the entry predates it, so absent always means unknown
    and `?` is never sent. The panel facts (`derived`, `idle_s`,
    `doing`, `doing_source`) come from the one reader
    `dashboard.agent_state`, timed against `now`; without `now` the
    row is timed against its own `last_seen`, so only callers that
    own no clock pass nothing.
    `command`/`command_age_s` name the command a live, busy unit is
    blocked on and its age in seconds (through `trees` and `host`,
    null when idle, dead or unread); the row's `doing` then reads the
    ticket's standing first (the fresh note, the ticket sentence, the
    humanized command), never the raw command. `doing_source` names
    the tier the `doing` line leads with. `ticket_by_key` is the
    ticket-row index `_ticket_index` builds (`reviewer_keys` the live
    reviewer tickets, `failed_keys` the recorded check failures):
    together they feed the sentence, so a busy row with no fresh note
    still says where the ticket stands; without them the row reads
    heartbeat-only, as before. `unpushed` is the worktree's unpushed
    commit count for the row's ticket (None reads heartbeat-only, as
    before): a positive count on a live or finished row reads `N local
    commits unpushed` on the Doing line and in `activity`.
    `activity` is the screen-safe
    phrase (`dashboard.activity` over `doing`): the tool or verb plus
    a basename, for screens that must never print a raw command line.
    `typical_s`/`long` is the long-runner verdict
    (`dashboard.long_running` over the running time and `histories`,
    the ended runs `_ended_runs` collects once per row set); only a
    live row ever reads `long`, so a run that once ran long stops
    counting once it ends, fails or is lost.
    `title` is the ticket's board title
    through `_row_title` (null when the ticket is unknown); `project` is
    the ticket's project, so an agent on a known ticket is never grouped
    under "no project". `status` is the one server-decided status word
    (`dashboard.agent_status` over the built row); `quiet_after_s` is
    the bound it reads, falling back to the registry default through
    `_quiet_after_s` when unusable. `unit_live` is the row's unit proof
    (True only when the manager lists its unit live); None derives it
    from `trees` through `_tree_live`, so a live unit with no registry
    entry passes True while rows built from the registry read their
    own table. `transcript_age_s` is seconds since the newest
    transcript or command event for the row (None when unknown,
    resolved once through `peek.latest_transcript_at`, the same helper
    the detail view reads).
    """
    from korapy import dashboard, profiles, registry

    ticket = entry.get("ticket")
    if not isinstance(ticket, dict):
        ticket = {}
    held = registry.ticket_of(entry)
    moment = now
    if moment is None:
        moment = entry.get("last_seen")
        if isinstance(moment, bool) or not isinstance(moment, (int, float)):
            moment = entry.get("started_at")
    bound = _quiet_after_s(quiet_after_s)
    command = _live_command(entry, state, trees, host, moment, bound)
    key = _tracker_key(entry if isinstance(entry, dict) else {}, repo_maps)
    if isinstance(ticket_by_key, dict) and key is not None:
        context = ticket_by_key.get(key)
    else:
        context = None
    try:
        panel = dashboard.agent_state(
            entry,
            state,
            moment,
            command=command,
            ticket=context,
            reviewer_live=key is not None and key in set(reviewer_keys or ()),
            ci="red" if key is not None and key in set(failed_keys or ()) else None,
            unpushed=unpushed,
        )
    except Exception:  # noqa: BLE001 - a broken note never breaks the row
        panel = {
            "derived": "unknown",
            "idle_s": "unknown",
            "doing": "unknown",
            "doing_source": "unknown",
        }
    project = ticket.get("project") or None
    role = entry.get("role")
    own = [run[2] for run in histories if run[0] == project and run[1] == role]
    wide = [run[2] for run in histories if run[1] == role]
    started = entry.get("started_at")
    if (
        isinstance(moment, bool)
        or not isinstance(moment, (int, float))
        or isinstance(started, bool)
        or not isinstance(started, (int, float))
    ):
        running_s = None
    else:
        running_s = max(0.0, float(moment) - float(started))
    typical_s, is_long = dashboard.long_running(running_s, own, wide, entry.get("max_time_s"))
    if state != registry.LIVE:
        is_long = False
    row = {
        "id": entry.get("id"),
        "project": project,
        "repo": held[0] if held else None,
        "number": held[1] if held else None,
        "runtime": entry.get("runtime"),
        "role": role,
        "profile": entry.get("profile") or profiles.DEFAULT_PROFILE_NAME,
        "model": entry.get("model"),
        "title": _row_title(entry, board_titles, repo_maps),
        "state": state,
        "derived": panel.get("derived"),
        "idle_s": panel.get("idle_s"),
        "doing": panel.get("doing"),
        "doing_source": panel.get("doing_source"),
        "activity": dashboard.activity(panel.get("doing")),
        "command": command.get("name") if isinstance(command, dict) else None,
        "command_age_s": command.get("age_s") if isinstance(command, dict) else None,
        "started_at": entry.get("started_at"),
        "last_seen": entry.get("last_seen"),
        "note": entry.get("note"),
        "typical_s": typical_s,
        "long": is_long,
    }
    if entry.get("started_by") in registry.STARTED_BY:
        row["started_by"] = entry.get("started_by")
    if unit_live is None:
        unit_live = _tree_live(entry, trees, host)
    row["status"] = dashboard.agent_status(row, bound, unit_live, transcript_age_s)
    return row


def _sort_key(row):
    """Sort rows by urgency, then `(project, repo, number, id)`.

    One fact, one place: the urgency order lives in `dashboard`, and
    every reader sorts through it.
    """
    from korapy import dashboard

    return dashboard.sort_key(row)


def default_board_titles():
    """`{(tracker repo, number): title}` from the host board store.

    The thin seam `collect_kwargs` reads through (tests inject fakes at
    this name); raises when the store cannot be read, so the caller
    degrades titles to null.
    """
    from korapy import board

    with board.open_store() as store:
        return store.titles()


def default_repo_maps(registered):
    """The per-project short-to-tracker maps for the snapshot join.

    The thin seam `collect_kwargs` reads through (tests inject fakes at
    this name); raises when the maps cannot be resolved, so the caller
    joins without them (short spellings keep themselves and only match
    same-spelled store rows).
    """
    from korapy import repomaps

    return repomaps.production_repo_maps(registered)


def default_unpushed_by_key(registry_view, repo_maps):
    """`{(tracker repo, number): ahead}` from the loop's push notices.

    The thin seam `collect_kwargs` reads through (tests inject fakes at
    this name): the loop records the observed unpushed count with every
    resume that sees ahead work, so the Doing line shows it with no
    per-snapshot git read. Only live and finished rows join; a missing
    or unreadable file reads {}, so every row reads heartbeat-only,
    exactly as before.
    """
    from korapy import drivestate, registry

    if isinstance(registry_view, Exception):
        return {}
    try:
        saved = drivestate.load_push_notices(drivestate.push_notice_path())
    except Exception:  # noqa: BLE001 - without notices every row reads heartbeat-only
        return {}
    if not isinstance(saved, dict):
        return {}
    live_finished = {registry.LIVE, registry.FINISHED}
    found = {}
    for item in registry_view if isinstance(registry_view, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        entry, state = item
        if state not in live_finished:
            continue
        key = _tracker_key(entry, repo_maps)
        if key is None:
            continue
        ahead = (saved.get(key) or {}).get("ahead")
        if isinstance(ahead, int) and not isinstance(ahead, bool) and ahead > 0:
            found[key] = ahead
    return found


def default_transcript_ages(registry_view, unit_tickets=None, now=None, host=None):
    """`{agent id: seconds since newest transcript event}` for live rows.

    The thin seam `collect_kwargs` reads through (tests inject fakes at
    this name): each same-host live or stale entry with a ticket resolves
    its newest transcript or command event time through
    `peek.latest_transcript_at` (the same helper the detail view reads),
    timed against `now` with negative skew clamped to zero. Entries with
    no ticket, a foreign host, a finished state, an unreadable session,
    or an unusable clock read absent, so their rows read heartbeat-only,
    exactly as before. Live units without a registry entry resolve under
    their ticket with the default role, but never overwrite a registry
    row's own reading. Never raises: one bad file never breaks the rest.
    """
    from korapy import peek, registry

    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return {}
    if not math.isfinite(float(now)):
        return {}
    out = {}

    def _store(agent_id, repo, number, role):
        if not isinstance(agent_id, str) or not agent_id or agent_id in out:
            return
        if not isinstance(repo, str) or not repo:
            return
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            return
        try:
            at = peek.latest_transcript_at(repo, number, role)
        except Exception:  # noqa: BLE001 - a bad session reads absent, never fatal
            return
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            return
        if not math.isfinite(float(at)):
            return
        try:
            age = max(0.0, float(now) - float(at))
        except (TypeError, ValueError, OverflowError):
            return
        if math.isfinite(age):
            out[agent_id] = age

    if isinstance(registry_view, (list, tuple)):
        for item in registry_view:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            entry, state = item
            if not isinstance(entry, dict):
                continue
            if state not in (registry.LIVE, registry.STALE):
                continue
            if host is not None and entry.get("host") != host:
                continue
            agent_id = entry.get("id")
            held = registry.ticket_of(entry)
            if held is None:
                continue
            _store(agent_id, held[0], held[1], entry.get("role"))
    if isinstance(unit_tickets, dict):
        for unit, raw in unit_tickets.items():
            if not isinstance(raw, dict):
                continue
            _store(unit, raw.get("repo"), raw.get("number"), None)
    return out


def default_unit_trees(entries, prefixes, host):
    """`{unit: tree_table reading}` for the same-host unit ids in `entries`.

    The thin seam `collect_kwargs` reads through (tests inject fakes at
    this name): entries are the registry entries as `registry.load_all`
    returns. An entry without a recorded host is never queried: the
    judge (`registry.status`) treats a hostless entry as foreign, so
    querying it would only spend a manager read on a table the judge
    ignores. None when the manager cannot be asked, so the caller reads
    heartbeat-only liveness, never worse; {} when no entry names a
    unit, without touching the manager at all.
    """
    from korapy import units

    try:
        ids = [
            entry.get("id")
            for entry in entries or ()
            if isinstance(entry, dict) and entry.get("host") and entry.get("host") == host
        ]
        wanted = units.agent_units(ids, prefixes or ())
        return units.tree_table(sorted(wanted))
    except Exception:  # noqa: BLE001 - an unreadable table reads as no table
        return None


def _missing_unit_entry(unit, ticket, host):
    """The registry-shaped entry for a live unit the registry never saw (pure).

    Every field the row builder reads, with no heartbeat to time: the
    row reads its ticket, a null everything else, and `stale` liveness
    with a proven-live unit, so the fleet shows it `quiet` instead of
    dropping it. `ticket` is the validated ticket dict the row joins
    its title through, or None when the ticket itself is unusable.
    """
    if not isinstance(ticket, dict):
        return None
    return {
        "id": unit,
        "runtime": None,
        "ticket": ticket,
        "ticket_source": None,
        "model": None,
        "role": None,
        "profile": None,
        "max_time_s": None,
        "started_by": None,
        "host": host,
        "started_at": None,
        "last_seen": None,
        "note": "",
        "ended_at": None,
        "outcome": None,
        "pr": None,
        "unit_cpu_s": None,
        "unit_cpu_at": None,
    }


def _agents_and_header(
    registry_view,
    now=None,
    board_titles=None,
    repo_maps=None,
    trees=None,
    host=None,
    quiet_after_s=None,
    unit_tickets=None,
    ticket_by_key=None,
    failed_keys=(),
    unpushed_by_key=None,
    transcript_ages=None,
):
    """`(fleet_header, agents)`: both error when the registry cannot be read.

    `unit_tickets` maps live unit ids to their ticket dicts (the
    collector's join over the manager listing): every live unit without
    a registry entry of its own lists as a quiet row, so the rows never
    undercount the fleet. Coverage is host-local: only a same-host
    entry covers its unit, since unit names repeat across hosts. With
    none the rows read the registry alone, exactly as before.
    `ticket_by_key` is the ticket-row index `_ticket_index` builds and
    `failed_keys` the recorded check failures: together with the live
    reviewer scan they feed each row's doing sentence, so a busy row
    with no fresh note still says where the ticket stands.
    """
    histories = _ended_runs(registry_view)
    reviewer_keys = _reviewer_keys(registry_view, repo_maps)
    counts = unpushed_by_key if isinstance(unpushed_by_key, dict) else {}
    ages = transcript_ages if isinstance(transcript_ages, dict) else {}
    rows = [
        _agent_row(
            entry,
            state,
            now,
            board_titles=board_titles,
            repo_maps=repo_maps,
            trees=trees,
            host=host,
            quiet_after_s=quiet_after_s,
            histories=histories,
            ticket_by_key=ticket_by_key,
            reviewer_keys=reviewer_keys,
            failed_keys=failed_keys,
            unpushed=counts.get(_tracker_key(entry, repo_maps)),
            transcript_age_s=ages.get(entry.get("id")) if isinstance(entry, dict) else None,
        )
        for entry, state in registry_view
    ]
    if unit_tickets:
        from korapy import registry

        covered = {
            entry.get("id")
            for entry, _state in registry_view or ()
            if isinstance(entry, dict) and entry.get("host") and entry.get("host") == host
        }
        for unit in sorted(unit_tickets):
            if not isinstance(unit, str) or not unit or unit in covered:
                continue
            raw = (unit_tickets or {}).get(unit)
            if not isinstance(raw, dict):
                continue
            try:
                ticket = registry.make_ticket(
                    raw.get("repo"), raw.get("number"), raw.get("project")
                )
            except registry.RegistryError:
                continue
            if ticket is None:
                continue
            found = _missing_unit_entry(unit, ticket, host)
            if found is None:
                continue
            rows.append(
                _agent_row(
                    found,
                    "stale",
                    now,
                    board_titles=board_titles,
                    repo_maps=repo_maps,
                    trees=trees,
                    host=host,
                    quiet_after_s=quiet_after_s,
                    histories=histories,
                    unit_live=True,
                    transcript_age_s=ages.get(unit),
                )
            )
    rows.sort(key=_sort_key)
    header = {
        "host": None,  # filled in by build, which owns `host`
        "now": None,  # filled in by build, which owns `now`
        "agents_live": sum(1 for row in rows if row["state"] == "live"),
        "agents_stale": sum(1 for row in rows if row["state"] == "stale"),
        "agents_finished": sum(1 for row in rows if row["state"] == "finished"),
    }
    return header, rows


def _capacity(registry_view, settings, host, project_shares=None):
    """`{total_cap, repo_cap, live, by_project, pending[, shares]}` (pure).

    `live` counts counted tickets, not entries: one ticket holds one slot
    no matter how many entries name it, exactly like
    `registry.counted_tickets`; like it, only this host's entries count.
    `pending` is not tracked yet and always reads `[]`. `shares` rides
    the fleet shares the registry reports (one row per registered
    project with its configured and effective share); without
    registrations the key stays absent, so older collectors keep
    their shape.
    """
    from korapy import registry

    total_cap = settings["admission.total_cap"]
    repo_cap = settings["admission.repo_cap"]
    tickets = {}
    if settings.get("registry.count_toward_cap", True):
        for entry, state in registry_view:
            if state != registry.LIVE or entry.get("host") != host:
                continue
            held = registry.ticket_of(entry)
            if held is None or held in tickets:
                continue
            ticket = entry.get("ticket")
            project = ticket.get("project") if isinstance(ticket, dict) else None
            tickets[held] = project or ""
    by_project = {}
    for held in sorted(tickets, key=lambda held: (tickets[held], held[0], held[1])):
        by_project.setdefault(tickets[held], 0)
        by_project[tickets[held]] += 1
    section = {
        "total_cap": total_cap,
        "repo_cap": repo_cap,
        "live": len(tickets),
        "by_project": by_project,
        "pending": [],
    }
    if project_shares is not None:
        section["shares"] = project_shares
    return section


def _disk(usage_fn):
    """`{paths: [...]}` for the state dir and the cache dir.

    Each row carries the short `label` the limits sentence reads
    (`state`, `cache`), so no sentence ever prints the path. A path
    that cannot be read gives `{path, label, error}`; an unresolvable
    directory gives a section `{"error": ...}`.
    """
    from korapy import paths

    try:
        names = (("state", paths.state_dir()), ("cache", paths.cache_dir()))
    except Exception as exc:  # noqa: BLE001 - one broken section must not break the rest
        return _section_error(exc)
    out = []
    for label, name in names:
        try:
            total, used, free = usage_fn(name)
        except Exception as exc:  # noqa: BLE001 - per-path failure, not a section failure
            out.append({"path": name, "label": label, "error": error_text(exc)})
        else:
            out.append({"path": name, "label": label, "total": total, "used": used, "free": free})
    return {"paths": out}


def default_live_unit_tickets(registered, live_by_owner):
    """`{live unit id: {"project", "repo", "number"}}` under registered prefixes (pure).

    The collector's join for the agents section over
    `resources.live_units_by_owner`'s listing: each owner's live units
    parse under its own registered prefix, so the snapshot names the
    ticket every live unit works. Owners without a registered prefix
    and units that no longer parse are skipped, failing closed, never
    guessed.
    """
    from korapy import units

    prefixes = {}
    for project in registered or ():
        name = getattr(project, "name", None)
        prefix = getattr(project, "unit_prefix", None)
        if isinstance(name, str) and name and isinstance(prefix, str) and prefix:
            prefixes.setdefault(name, prefix)
    out = {}
    for owner, names in (live_by_owner or {}).items():
        prefix = prefixes.get(owner)
        if prefix is None:
            continue
        for unit in names or ():
            if not isinstance(unit, str) or not unit or unit in out:
                continue
            try:
                parsed = units.parse_unit(prefix, unit)
            except Exception:  # noqa: BLE001 - an unreadable name never breaks the join
                continue
            if parsed is None:
                continue
            repo, number, _gen = parsed
            out[unit] = {"project": owner, "repo": repo, "number": number}
    return out


def default_measured(scope, name, project=None):
    """Measured slice use through the real cgroup files, or None.

    `scope` is `"agent"` (name is the unit id) or `"project"` (name is
    the project). Anything unreadable or unresolvable reads None: a
    missing leaf is routine (a foreign agent, a drifted layout), so it
    stays silent, while host-level misses surface through the pressure
    notes instead. Never raises.
    """
    from korapy import resources, units

    try:
        if scope == "agent":
            if not project:
                return None
            directory = units.agent_cgroup(project, name)
        elif scope == "project":
            if not name:
                return None
            directory = units.project_cgroup(name)
        else:
            return None
        measured, _notes = resources.read_slice_use(directory)
        return measured
    except Exception:  # noqa: BLE001 - a missing leaf reads null, never an error
        return None


def resources_section(
    registry_view,
    host,
    limits,
    pressure,
    pressure_notes=(),
    measured_fn=None,
    *,
    live_by_owner,
    project_names,
    now=None,
):
    """The `resources` snapshot section from plain data.

    `now` times the per-row panel facts; without it each row times
    against its own `last_seen` (see `_agent_row`).

    Charged usage is `resources.charge_live_units` over the registry
    view and `live_by_owner`, the same sum the launch gate admits
    from, so totals and per-project attribution are identical: a unit
    counts for the project its ticket names when registered, else the
    project whose listing owns it, never an empty name. A registry
    entry whose unit is gone holds no share and reads zero, as does
    every entry of another state; only listed units charge. A missing
    role reads as the default role, and a launchable role with no price
    charges its built-in default through `resources.role_charge`, so
    the snapshot matches what the gate priced. `live_by_owner` maps an
    owning project to its live unit
    names as `resources.live_units_by_owner` builds it; `project_names`
    holds the registered project names, passed explicitly rather than
    derived from the listing keys. `host` scopes nothing in the sum,
    the listing already does, and stays for the callers that pass the
    host they listed on.

    Measured use comes from `measured_fn(scope, name, project)`: one
    call per charged agent under its owning project, one per charged
    project; a failing call reads null. `pressure_notes` names the
    unreadable pressure files and any unreadable units listing. Raises
    the registry exception when the registry could not be read, so the
    section errors with it.
    """
    from korapy import resources

    if isinstance(registry_view, Exception):
        raise registry_view
    if limits is None:
        roles = {}
        host_budget = None
    elif isinstance(limits, resources.Limits):
        roles = limits.roles
        host_budget = limits.host
    elif isinstance(limits, Mapping):
        raw_roles = limits.get("roles")
        if raw_roles is None:
            roles = {}
        elif isinstance(raw_roles, Mapping):
            roles = raw_roles
        else:
            raise resources.LimitsError(
                f"roles must be a mapping of role names to charges, not {raw_roles!r}"
            )
        host_budget = limits.get("host")
    else:
        raise resources.LimitsError(f"limits must be a Limits table, not {limits!r}")
    if not isinstance(live_by_owner, Mapping):
        raise resources.LimitsError(
            f"live units must be a mapping of owner to unit names, not {live_by_owner!r}"
        )
    names = set(project_names)
    charged, per_unit = resources.charge_live_units(registry_view, live_by_owner, names, roles)
    zeros = resources.Usage()
    rows = []
    for entry, state in registry_view:
        row = _agent_row(entry, state, now)
        if row["id"] in per_unit:
            owner, cost = per_unit[row["id"]]
            measured = None
            if measured_fn is not None:
                try:
                    measured = resources.measured_dict(measured_fn("agent", row["id"], owner))
                except Exception:  # noqa: BLE001 - a missing leaf reads null
                    measured = None
            rows.append(
                {
                    "id": row["id"],
                    "project": row["project"],
                    "role": row["role"],
                    "state": state,
                    "charged": resources.usage_dict(cost),
                    "measured": measured,
                }
            )
        else:
            rows.append(
                {
                    "id": row["id"],
                    "project": row["project"],
                    "role": row["role"],
                    "state": state,
                    "charged": resources.usage_dict(zeros),
                    "measured": None,
                }
            )
    measured_by_project = {}
    for name in charged.by_project:
        if measured_fn is None:
            measured_by_project[name] = None
            continue
        try:
            measured_by_project[name] = resources.measured_dict(measured_fn("project", name))
        except Exception:  # noqa: BLE001 - a missing slice reads null
            measured_by_project[name] = None
    report = resources.capacity_report(
        host_budget=host_budget,
        charged=charged,
        pressure=pressure,
    )
    return {
        "schema_version": report["schema_version"],
        "host_budget": report["host_budget"],
        "charged": report["charged"],
        "by_project": report["by_project"],
        "measured_by_project": measured_by_project,
        "agents": rows,
        "pressure": report["pressure"],
        "notes": list(pressure_notes or []),
    }


def build(
    now,
    host,
    registry_view,
    quota_view,
    settings,
    usage_fn=None,
    drive_view=None,
    resources_view=None,
    tickets_view=None,
    events_view=None,
    doctor_view=None,
    board_titles=None,
    repo_maps=None,
    project_shares=None,
    github_view=None,
    github_pacing=0.0,
    holds_view=None,
    needsyou_view=None,
    stale_s=None,
    projects_view=None,
    quota_low_pct=None,
    unit_trees=None,
    ops_root=None,
    unit_tickets=None,
    mergerefusals_view=None,
    merge_refusal_max_age_s=None,
    unpushed_by_key=None,
    transcript_ages=None,
    shipgate_view=None,
    ship_cooldown_s=None,
    ship_max_load_factor=None,
    uireview_view=None,
):
    """The snapshot document from plain data (pure, except disk paths).

    `registry_view` is `[(entry, status)]` as `registry.visible` returns,
    or the exception reading it raised. `quota_view` is the dict
    `quotacli.snapshot` returns, or the exception reading it raised.
    `settings` is a plain dict of the `admission.*` and
    `registry.count_toward_cap` values, or the exception reading it
    raised. `usage_fn(path)` reports `(total, used, free)` and defaults
    to `shutil.disk_usage`. `drive_view` is the dict `drivestate.drive_status`
    returns, or the exception reading it raised; None reads as a section
    error, since nothing collected it. `resources_view` is the dict
    `resources_section` returns, or the exception reading it raised;
    None reads as a section error too, and a broken registry errors it
    like the capacity section. `tickets_view` is the list
    `tickets.build_section` returns, or the exception reading it raised;
    None reads as a section error too, since nothing collected it.
    `events_view` is the `coordevents`
    unresolved rows (or the exception reading them raised); None reads
    the attention panel as `unknown`, never an error, since the panel
    is additive and must not degrade the server. `doctor_view` is the
    last recorded doctor checks (`doctorrecord.load_last_checks`), or the
    exception reading them raised; None reads the band's doctor rows
    as `unknown`. `board_titles` maps `(tracker repo, number)` to board
    titles (or the exception reading them raised); None reads every row
    title as null, the way the dashboard read before titles existed.
    `pipeline` derives from the built tickets rows through
    `tickets.pipeline_counts`, mirroring the tickets error body when
    the rows never built.
    `repo_maps` is the per-project short-to-tracker maps the title join
    and the needs-you joins resolve through; None joins on the ticket
    spelling as-is.
    `project_shares` rides the fleet share rows into the capacity
    section; None leaves the key absent.
    `github_view` is the budget `github.budget.load` returns, or None
    when nothing was recorded yet: both buckets then read as None
    ("no reading yet"), never an error, and only budget numbers reach
    the section. `github_pacing` is the pacer's remaining cooldown in
    seconds. `holds_view` is the collected holds inputs
    (`collect_holds_view`), or the exception collecting them raised;
    None reads the loop as unknown and the lists as unknown, since the
    panel is additive and must not degrade the server. `needsyou_view`
    is the collected needs-you inputs (`needsyou.gather`), or the
    exception collecting them raised; None reads no decisions, never
    an error, since decisions only exist after a sync writes them.
    `mergerefusals_view` is the recorded merge refusals
    (`mergerefusals.load`), or the exception reading them raised;
    None reads the refusal rows as `unknown`, never an error.
    `merge_refusal_max_age_s` is the effective
    `merge.refusal_max_age_s` setting the collector threads through;
    None reads the registered default, so older callers keep their
    shape.
    `shipgate_view` is the recorded gave-up ships
    (`shipgate.load`), or the exception reading them raised;
    None reads the give-up rows as `unknown`, never an error.
    `ship_cooldown_s` is the effective `ship.cooldown_s` setting the
    collector threads through; None reads the registered default, so
    older callers keep their shape. `ship_max_load_factor` is the
    effective `admission.max_load_factor` setting the collector
    threads through; None leaves the retry verdict unknown, so older
    callers without the threshold never grade. The per-row retry
    verdict reads the load per cpu from the resources pressure and the
    threshold from this setting, so the band and the admission gate
    grade the same load.
    `uireview_view` is the UI-waiting rows (`uireview.collect_waiting`
    over the built tickets rows, the session scans and the record
    dir), or the exception collecting them raised; None reads the
    waiting rows as `unknown`, never an error.
    `stale_s` is the single quiet bound in seconds for both the agent
    `status` word and the row `command` fact, resolved once through
    `_quiet_after_s` (an unusable value reads the registry default,
    and the header stamps the resolved bound); None leaves the key
    absent and both read the registry default, like `project_shares`.
    In production `collect_kwargs` threads the same validated
    `cfg["stale_s"]` here and into `registry.visible`, so the row and
    the registry state agree. `unit_tickets` maps live unit ids to
    their ticket dicts (the `default_live_unit_tickets` join over the
    manager listing): every live unit without a registry entry of its
    own lists as a quiet row, so the rows never undercount the fleet;
    None reads the registry alone, exactly as before. `unpushed_by_key`
    maps `(tracker repo, number)` to the worktree's unpushed commit
    count (the `default_unpushed_by_key` join over the loop's
    push-notice file): a positive count on a live or finished row
    reads `N local commits unpushed` on the Doing line and in
    `activity`; None reads every row heartbeat-only, exactly as
    before. `unit_trees` maps unit names to
    their `units.tree_table` readings for the rows' command facts; None
    reads every row heartbeat-only, exactly as before.
    `transcript_ages` maps agent ids to seconds since the newest
    transcript or command event (the `default_transcript_ages` join over
    the live session activity files through `peek.latest_transcript_at`,
    the same helper the detail view reads); None reads every row
    heartbeat-only, exactly as before.
    `ops_root` is the ops root the server serves from, stamped on the
    fleet header so senders can scope their writes to it; None leaves
    the key absent, like an older server. Only an upward search that
    finds a korapy.toml stamps: a registered-project fallback without
    one leaves the key absent too, since `answer --root` rejects it.
    `projects_view` is the list `collect_kwargs` builds from
    `projects.project_modes`, or the exception collecting it raised;
    None reads the section as not collected. `quota_low_pct` is the
    effective `quota.low_pct` setting the collector threads through
    for the allowance tick; None reads the registered default, so
    older callers keep their shape. Sections fail independently: a
    broken one reads `{"error": ...}` while the rest still print.
    """
    from korapy import dashboard
    from korapy.github import budget as github_budget

    if usage_fn is None:
        usage_fn = shutil.disk_usage
    if isinstance(tickets_view, list):
        ticket_rows = tickets_view
    else:
        ticket_rows = None
    ticket_by_key = _ticket_index(ticket_rows, repo_maps)
    agent_keys = set()
    for item in registry_view if isinstance(registry_view, (list, tuple)) else ():
        if isinstance(item, (list, tuple)) and len(item) == 2 and isinstance(item[0], dict):
            key = _tracker_key(item[0], repo_maps)
            if key is not None:
                agent_keys.add(key)
    failed_keys = _failed_keys(needsyou_view, agent_keys)
    if isinstance(registry_view, Exception):
        header = agents = _section_error(registry_view)
    else:
        try:
            bound = _quiet_after_s(stale_s)
            header, agents = _agents_and_header(
                registry_view,
                now,
                board_titles=board_titles,
                repo_maps=repo_maps,
                trees=unit_trees,
                host=host,
                quiet_after_s=bound,
                unit_tickets=unit_tickets,
                ticket_by_key=ticket_by_key,
                failed_keys=failed_keys,
                unpushed_by_key=unpushed_by_key,
                transcript_ages=transcript_ages,
            )
        except Exception as exc:  # noqa: BLE001 - one broken section must not break the rest
            header = agents = _section_error(exc)
        else:
            header["host"] = host
            header["now"] = now
            try:
                header["tz_offset_s"] = dashboard.local_offset_s(now)
            except Exception:  # noqa: BLE001 - a broken clock never breaks the header
                header["tz_offset_s"] = "unknown"
            try:
                header["now_iso"] = dashboard.now_iso(now)
            except Exception:  # noqa: BLE001 - a broken clock never breaks the header
                header["now_iso"] = "unknown"
            if stale_s is not None:
                header["stale_s"] = bound
            if ops_root is not None:
                header["ops_root"] = ops_root
    if isinstance(quota_view, Exception):
        quota = _section_error(quota_view)
    else:
        try:
            quota = dashboard.with_honest_quota(quota_view)
        except Exception:  # noqa: BLE001 - honesty fields never break the section
            quota = quota_view
    if isinstance(settings, Exception) or isinstance(registry_view, Exception):
        capacity = _section_error(settings if isinstance(settings, Exception) else registry_view)
    else:
        try:
            capacity = _capacity(registry_view, settings, host, project_shares=project_shares)
        except Exception as exc:  # noqa: BLE001 - one broken section must not break the rest
            capacity = _section_error(exc)
    if isinstance(registry_view, Exception):
        resources = _section_error(registry_view)
    elif isinstance(resources_view, Exception):
        resources = _section_error(resources_view)
    elif resources_view is None:
        resources = _section_error(ValueError("resources section not collected"))
    else:
        resources = resources_view
    try:
        disk = _disk(usage_fn)
    except Exception as exc:  # noqa: BLE001 - one broken section must not break the rest
        disk = _section_error(exc)
    if drive_view is None:
        drive = _section_error(ValueError("drive section not collected"))
    elif isinstance(drive_view, Exception):
        drive = _section_error(drive_view)
    elif isinstance(drive_view, dict):
        drive = drive_view
    else:
        drive = _section_error(ValueError(f"drive section is {type(drive_view).__name__}"))
    if tickets_view is None:
        tickets = _section_error(ValueError("tickets section not collected"))
    elif isinstance(tickets_view, Exception):
        tickets = _section_error(tickets_view)
    elif isinstance(tickets_view, list):
        tickets = tickets_view
    else:
        tickets = _section_error(ValueError(f"tickets section is {type(tickets_view).__name__}"))
    if isinstance(tickets, list):
        from korapy import tickets as tickets_mod

        try:
            pipeline = tickets_mod.pipeline_counts(tickets)
        except Exception as exc:  # noqa: BLE001 - one broken section must not break the rest
            pipeline = _section_error(exc)
    else:
        pipeline = dict(tickets)
    if projects_view is None:
        projects = _section_error(ValueError("projects section not collected"))
    elif isinstance(projects_view, Exception):
        projects = _section_error(projects_view)
    elif isinstance(projects_view, list):
        projects = projects_view
    else:
        projects = _section_error(ValueError(f"projects section is {type(projects_view).__name__}"))
    try:
        held = dashboard.held_attention(holds_view, now=now)
    except Exception:  # noqa: BLE001 - the panel never breaks the document
        held = "unknown"
    try:
        from korapy import mergerefusals

        if mergerefusals_view is None or isinstance(mergerefusals_view, Exception):
            refusals = "unknown"
        else:
            refusals = mergerefusals.stale(mergerefusals_view, now, merge_refusal_max_age_s)
    except Exception:  # noqa: BLE001 - the panel never breaks the document
        refusals = "unknown"
    try:
        from korapy import shipgate

        if shipgate_view is None or isinstance(shipgate_view, Exception):
            ships: object = "unknown"
        else:
            load = None
            if isinstance(resources, dict):
                pressure = resources.get("pressure") or {}
                if isinstance(pressure, dict):
                    load = pressure.get("load_per_cpu")
            ships = shipgate.stale(shipgate_view, now, ship_cooldown_s, load, ship_max_load_factor)
    except Exception:  # noqa: BLE001 - the panel never breaks the document
        ships = "unknown"
    if uireview_view is None or isinstance(uireview_view, Exception):
        waiting = "unknown"
    else:
        waiting = uireview_view
    try:
        attention = dashboard.attention(events_view, doctor_view, held, refusals, ships, waiting)
    except Exception as exc:  # noqa: BLE001 - the panel never breaks the document
        attention = {"state": "error", "error": error_text(exc)}
    try:
        plan = dashboard.plan_projection(drive_view, now)
    except Exception as exc:  # noqa: BLE001 - the panel never breaks the document
        plan = {"state": "error", "error": error_text(exc)}
    try:
        github = github_budget.section(github_view, github_pacing)
    except Exception:  # noqa: BLE001 - the budget section never breaks the document
        github = github_budget.section(None, 0.0)
    try:
        holds = dashboard.holds(drive_view, holds_view)
    except Exception:  # noqa: BLE001 - the panel never breaks the document
        holds = {
            "loop": dict(dashboard.UNKNOWN_LOOP),
            "tickets": "unknown",
            "area_locks": "unknown",
        }
    try:
        from korapy import needsyou

        needs_you = needsyou.build_section(
            now=now,
            agents=agents,
            tickets=tickets,
            drive_view=drive if isinstance(drive, dict) else drive_view,
            doctor_view=doctor_view,
            holds=holds,
            collected=needsyou_view,
            repo_maps=repo_maps,
        )
    except Exception as exc:  # noqa: BLE001 - a broken section errors while the rest still print
        needs_you = _section_error(exc)
    try:
        from korapy import limits

        limits_section = limits.build_section(
            quota=quota,
            capacity=capacity,
            resources=resources,
            drive=drive,
            disk=disk,
            github=github,
            holds=holds,
            low_pct=quota_low_pct,
        )
    except Exception:  # noqa: BLE001 - the panel never breaks the document
        line = quota_low_pct
        if isinstance(line, bool) or not isinstance(line, (int, float)) or not math.isfinite(line):
            line = 90  # quota.DEFAULT_LOW_PCT owns this; unreachable when limits is
        limits_section = {
            "verdict": [],
            "provider": {"so_what": None, "low_pct": line},
            "github": {"so_what": None},
            "slots": {"so_what": None, "cpu_tick": None, "mem_tick": None},
            "disk": {"so_what": None},
        }
    if isinstance(agents, list):
        summary: dict = dashboard.agents_summary(agents)
    else:
        summary = dict(agents)
    doc = {
        "schema_version": SCHEMA_VERSION,
        "fleet_header": header,
        "agents": agents,
        "agents_summary": summary,
        "quota": quota,
        "capacity": capacity,
        "resources": resources,
        "disk": disk,
        "drive": drive,
        "tickets": tickets,
        "pipeline": pipeline,
        "projects": projects,
        "needs_you": needs_you,
        "attention": attention,
        "plan": plan,
        "github": github,
        "holds": holds,
        "limits": limits_section,
    }
    return doc


def _all_failed(doc):
    """Whether every readable section failed: nothing at all could be read."""
    return all(is_error_section(doc.get(section)) for section in ERROR_SECTIONS)


def _finite_count(value):
    """`value` when it is a finite number, else 0.

    A hand-crafted document can carry NaN or infinity where the real
    producer only ever writes ints; the dashboard reads those as 0, so
    the human view does the same instead of printing `nan`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value if math.isfinite(value) else 0


def _show(doc):
    """The human view: one short table per section, agents first."""
    agents = doc.get("agents")
    if isinstance(agents, list):
        header = doc.get("fleet_header") or {}
        print(
            f"agents: {header.get('agents_live', 0)} live,"
            f" {header.get('agents_stale', 0)} stale,"
            f" {_finite_count(header.get('agents_finished', 0))} finished"
        )
        for row in agents:
            if row["repo"] is None:
                ticket = "-"
            else:
                project = f"{row['project']}/" if row["project"] else ""
                ticket = f"{project}{row['repo']} #{row['number']}"
            note = f"  {row['note']}" if row.get("note") else ""
            role = row.get("role") or "-"
            derived = row.get("derived") or "unknown"
            activity = f" ({row['activity']})" if row.get("activity") else ""
            print(
                f"  {row['id']}  {row['runtime']}  {role}  {row['state']}/{derived}  {ticket}{activity}{note}"
            )
    else:
        _err(
            f"agents: {agents.get('error', 'unreadable') if isinstance(agents, dict) else 'unreadable'}"
        )
    header = doc.get("fleet_header")
    if isinstance(header, dict) and "host" in header:
        print(f"host: {header['host']}  now: {header['now']}")
    quota = doc.get("quota")
    if isinstance(quota, dict) and "providers" in quota:
        from korapy import quotacli

        now = quota.get("now")
        states = []
        for name, info in sorted(quota["providers"].items()):
            bit = f"{name}={info.get('state')}"
            notes = []
            read_at = info.get("read_at")
            if read_at is not None and now is not None:
                try:
                    notes.append(f"read {quotacli.format_age(now - read_at)}")
                except TypeError:
                    pass
            reason = quotacli.stale_reason(info)
            if reason is not None:
                notes.append(f"stale: {reason}")
            if notes:
                bit += f" ({', '.join(notes)})"
            states.append(bit)
        print(f"quota: {', '.join(states) if states else 'no providers'}")
    else:
        _err(
            f"quota: {quota.get('error', 'unreadable') if isinstance(quota, dict) else 'unreadable'}"
        )
    capacity = doc.get("capacity")
    if isinstance(capacity, dict) and "live" in capacity:
        projects = ", ".join(
            f"{name or '-'}={count}" for name, count in sorted(capacity["by_project"].items())
        )
        print(
            f"capacity: {capacity['live']}/{capacity['total_cap']} live"
            f" (repo cap {capacity['repo_cap']})" + (f"  {projects}" if projects else "")
        )
    else:
        _err(
            f"capacity: {capacity.get('error', 'unreadable') if isinstance(capacity, dict) else 'unreadable'}"
        )
    resources = doc.get("resources")
    if isinstance(resources, dict) and isinstance(resources.get("charged"), dict):
        charged = resources["charged"]
        budget = resources.get("host_budget") or {}
        parts = []
        for dim, short, unit in (
            ("cpu_m", "cpu", "m"),
            ("memory_mb", "mem", "MB"),
            ("pids", "pids", ""),
        ):
            used = charged.get(dim)
            whole = budget.get(dim)
            parts.append(
                f"{short} {used}/{whole}{unit}" if whole is not None else f"{short} {used}{unit}"
            )
        print(f"resources: charged {', '.join(parts)}")
        pressure = resources.get("pressure") or {}
        load = pressure.get("load_per_cpu")
        mem = pressure.get("mem_available_pct")
        if load is None and mem is None:
            print("pressure: unknown")
        else:
            bits = []
            if load is not None:
                bits.append(f"load {load:.2f}/cpu")
            if mem is not None:
                bits.append(f"mem {mem:.1f}% avail")
            bits.append("saturated" if pressure.get("saturated") else "ok")
            print(f"pressure: {', '.join(bits)}")
        for note in resources.get("notes") or []:
            print(f"  note: {note}")
    else:
        _err(
            f"resources: {resources.get('error', 'unreadable') if isinstance(resources, dict) else 'unreadable'}"
        )
    disk = doc.get("disk")
    if isinstance(disk, dict) and "paths" in disk:
        for item in disk["paths"]:
            if "error" in item:
                print(f"  {item['path']}: {item['error']}")
            else:
                print(
                    f"  {item['path']}: total {item['total']} used {item['used']} free {item['free']}"
                )
    else:
        _err(f"disk: {disk.get('error', 'unreadable') if isinstance(disk, dict) else 'unreadable'}")
    drive = doc.get("drive")
    if isinstance(drive, dict) and "error" not in drive:
        skipped = drive.get("skipped_by_reason") or {}
        skipped_total = sum(skipped.values())
        print(
            f"drive: last pass {drive.get('last_pass_at')} exit {drive.get('last_exit')},"
            f" started {drive.get('started', 0)} skipped {skipped_total}"
            f" released {drive.get('released', 0)} gave up {drive.get('gave_up', 0)}"
        )
        cap = drive.get("max_starts_per_day")
        if cap is None:
            cap_words = f"  {drive.get('starts_today', 0)} starts today (no daily cap)"
        else:
            cap_words = (
                f"  {drive.get('starts_today', 0)}/{cap} starts today"
                f" ({drive.get('starts_remaining', 0)} remaining)"
            )
        print(
            cap_words
            + ("  paused: " + str(drive.get("pause_reason")) if drive.get("paused") else "")
            + ("  lock held" if drive.get("lock_held") else "")
        )
        for code in sorted(skipped):
            print(f"  skip {code}: {skipped[code]}")
    else:
        _err(
            f"drive: {drive.get('error', 'unreadable') if isinstance(drive, dict) else 'unreadable'}"
        )
    github = doc.get("github")
    if isinstance(github, dict) and isinstance(github.get("buckets"), dict):
        bits = []
        for name in ("rest", "graphql"):
            bucket = github["buckets"].get(name) or {}
            if bucket.get("remaining") is None:
                bits.append(f"{name}: no reading yet")
            else:
                limit = bucket.get("limit")
                bits.append(
                    f"{name} {bucket.get('remaining')}/{limit if limit is not None else '?'}"
                )
        pacing = github.get("pacing") or {}
        if pacing.get("limited"):
            bits.append(f"cooldown {pacing.get('cooldown_remaining_s')}s")
        print(f"github: {', '.join(bits)}")
    else:
        _err(
            f"github: {github.get('error', 'unreadable') if isinstance(github, dict) else 'unreadable'}"
        )
    holds = doc.get("holds")
    if isinstance(holds, dict) and "loop" in holds:
        loop = holds["loop"]
        if isinstance(loop, dict):
            if loop.get("paused") == "unknown":
                print("holds: unknown")
            elif loop.get("paused"):
                print(f"holds: paused ({loop.get('reason')}) since {loop.get('since')}")
            elif loop.get("frozen"):
                print(f"holds: frozen ({loop.get('reason')}) since {loop.get('since')}")
            else:
                print("holds: loop running")
            for ticket in holds.get("tickets") or []:
                if isinstance(ticket, dict):
                    print(f"  held {ticket.get('ref')}")
            for lock in holds.get("area_locks") or []:
                if isinstance(lock, dict):
                    print(f"  area {lock.get('area')} held by {lock.get('holder')}")
        else:
            _err(f"holds: {loop!r} unreadable")


def _settings_root(start):
    """The ops root owning `start`, or None when no project claims it.

    The nearest directory above `start` holding `korapy.toml` wins; else
    the registered project whose root or clone holds `start`. A broken
    registration or project file is skipped, never fatal: the caller
    falls back to the host defaults.
    """
    from korapy import projects, settings

    root = settings.find_root(start)
    if root is not None:
        return root
    want = os.path.realpath(start)
    try:
        registered = projects.load_all()
    except projects.ProjectsError:
        return None
    for project in registered:
        if _covers(project.root, want):
            return project.root
    return None


def _covers(root, want):
    """Whether the project at `root` holds the path `want`.

    A project holds its root, and any path under a clone its
    `[[repo]]` entries cover. Clone matching goes through
    `settings.covering_repo`, the one place that maps a clone to its
    entry; a file that reads broken holds nothing.
    """
    from korapy import settings

    real_root = os.path.realpath(root)
    if want == real_root or _below(want, real_root):
        return True
    here = want
    while True:
        try:
            if settings.covering_repo(root, here) is not None:
                return True
        except settings.SettingsError:
            return False
        parent = os.path.dirname(here)
        if parent == here:
            return False
        here = parent


def _below(path, parent):
    """Whether real path `path` lies strictly below real path `parent`."""
    if path == parent:
        return False
    try:
        return os.path.commonpath([path, parent]) == parent
    except ValueError:
        return False


def collect_holds_view(resolved, repo_maps):
    """The holds inputs from host state: plain data for `dashboard.holds`.

    Reads the freeze record's creation time, the pause file's
    modification time, the open board rows shaped plainly, and each
    registered project's area prefix. `repo_maps` is the per-project
    short-to-tracker maps the caller already resolved (None joins on
    the ticket spelling as-is): the one maps resolver feeds the
    title join and the holds attribution alike. No GitHub, no
    network, no service control. Every sub-read fails into its
    unknown shape, never raises: a missing source reads unknown
    beside the healthy parts. `project_area_errors` maps each
    project whose area configuration fails to resolve to its
    message; such a project stays out of `project_prefix` (fail
    closed, read as opted out), so triage names the message here
    while the drive pass refuses its starts.
    """
    from korapy import board, drivestate, freeze, hold, projects, repomaps

    try:
        label = resolved["board.hold_label"]
    except Exception:  # noqa: BLE001 - an unregistered key reads the default label
        label = hold.HOLD_LABEL
    if not isinstance(label, str):
        label = hold.HOLD_LABEL
    try:
        max_age_s = resolved["board.hold_max_age_s"]
    except Exception:  # noqa: BLE001 - an unregistered key reads the default window
        max_age_s = hold.DEFAULT_HOLD_MAX_AGE_S
    max_age_s = hold.window_or_default(max_age_s)
    try:
        record = freeze.read_freeze(freeze.freeze_path())
    except Exception:  # noqa: BLE001 - the drive section already reports the broken freeze
        record = None
    freeze_created = None
    if isinstance(record, dict):
        created = record.get("created_at")
        if isinstance(created, (int, float)) and not isinstance(created, bool):
            freeze_created = created
    try:
        pause_since = os.path.getmtime(drivestate.hard_pause_path())
    except OSError:
        try:
            pause_since = os.path.getmtime(drivestate.pause_path())
        except OSError:
            pause_since = None
    try:
        registered = projects.load_all()
    except Exception:  # noqa: BLE001 - without names rows list with null projects
        registered = []
    prefixes = {}
    area_errors: dict = {}
    if registered:
        try:
            configs, area_errors = repomaps.area_configs_for(registered)
        except Exception:  # noqa: BLE001 - without prefixes no row holds an area
            configs = {}
            area_errors = {}
        for name, triple in (configs or {}).items():
            try:
                prefix = triple[0]
            except (TypeError, IndexError):
                continue
            if isinstance(prefix, str) and prefix:
                prefixes[name] = prefix
    try:
        with board.open_store() as store:
            found = store.items(state="open")
            rows = [
                {
                    "repo": item.repo,
                    "number": item.number,
                    "labels": list(item.labels or []),
                    "agent": item.agent or "",
                    "external": bool(item.external),
                    "priority": item.priority if isinstance(item.priority, str) else "",
                    "extra": dict(item.extra) if isinstance(item.extra, dict) else {},
                    "tracker_updated_at": item.tracker_updated_at,
                }
                for item in found
            ]
    except Exception:  # noqa: BLE001 - one broken reader must not break the rest
        rows = "unknown"
    return {
        "freeze_created": freeze_created,
        "pause_since": pause_since,
        "hold_label": label,
        "hold_max_age_s": max_age_s,
        "rows": rows,
        "repo_maps": repo_maps if isinstance(repo_maps, dict) else None,
        "project_prefix": prefixes,
        "project_area_errors": (
            {name: message for name, message in area_errors.items() if isinstance(name, str)}
            if isinstance(area_errors, dict)
            else {}
        ),
    }


def collect_kwargs() -> dict:
    """Keyword arguments for `build` from the host's local readers.

    One shared helper so the `snapshot` verb and `serve.collect`
    cannot diverge: settings load, registry config, validated limits,
    the host budget, and the registry, quota, drive, board, pressure
    and tickets readers in that order. Settings and limit errors
    propagate; section readers fail into the returned values, never
    raise. The budget, pressure and slice readers never touch the
    ledger: the hub path built from this report cannot write it.
    """
    from korapy import (
        accounts,
        admission,
        coordevents,
        doctorrecord,
        drivestate,
        freeze,
        needsyou,
        projects,
        quota_ledger,
        quotacli,
        registry,
        resources,
        settings,
        tickets,
        units,
    )

    settings_root = _settings_root(os.getcwd())
    # The stamped root scopes the TUI's `answer --root`, which rejects a
    # dir without korapy.toml: only the upward search stamps, never the
    # registered-project fallback, so a bare send keeps working from the
    # TUI's own directory when the server has no project file upward.
    ops_root = settings.find_root(os.getcwd())
    resolved = settings.load(root=settings_root)
    cfg = registry.config(resolved)
    plain = {
        "admission.total_cap": resolved["admission.total_cap"],
        "admission.repo_cap": resolved["admission.repo_cap"],
        "admission.reserve_for_resumes": resolved["admission.reserve_for_resumes"],
        "registry.count_toward_cap": cfg["count_toward_cap"],
    }
    admission.validate_limits(
        admission.Limits(
            total=plain["admission.total_cap"],
            repo_cap=plain["admission.repo_cap"],
            reserve=admission.check_reserve(plain["admission.reserve_for_resumes"]),
        )
    )
    limits = resources.config(resolved)
    low_pct = resolved["quota.low_pct"]
    now = time.time()
    host = socket.gethostname()
    try:
        registered = projects.load_all()
    except Exception as exc:  # noqa: BLE001 - without names nothing is attributable
        registered = exc
    try:
        if isinstance(registered, Exception):
            prefixes = {resolved["agents.unit_prefix"]}
        else:
            prefixes = {entry.unit_prefix for entry in registered}
            prefixes.add(resolved["agents.unit_prefix"])
        # The registry dir is read twice per snapshot: once here for the
        # unit table and once inside `registry.visible`. An agent that
        # registers between the two reads has no tree, so its row reads
        # heartbeat-only for one snapshot (fail-closed, never worse)
        # and self-heals on the next.
        loaded_entries = registry.load_all()
        unit_trees = default_unit_trees(loaded_entries, prefixes, host)
    except Exception:  # noqa: BLE001 - without a table liveness reads heartbeat-only
        loaded_entries = []
        unit_trees = None
    try:
        registry_view = registry.visible(now, cfg=cfg, trees=unit_trees)
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        registry_view = exc
    try:
        # Stamp the current tree CPU totals for the next sample: this
        # snapshot judges advancing from the previous watermark, the
        # next judges from this one. Best-effort only, never fatal, and
        # only for entries this snapshot already loaded (a mid-collect
        # registration keeps heartbeat-only until the next pass).
        if isinstance(unit_trees, dict):
            registry.record_tree_cpu(loaded_entries, unit_trees, now)
    except Exception:  # noqa: BLE001 - an unstamped table still reads, never worse
        pass
    try:
        quota_view = quotacli.snapshot(
            accounts.providers(), quota_ledger.load(), now, low_pct=low_pct
        )
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        quota_view = exc
    try:
        pass_gap_s = drivestate.period_s(resolved["drive.period"])
    except (KeyError, TypeError, ValueError):
        # A settings table that never heard of `drive.period` (or a
        # gap that no longer parses) reads the shipped gap downstream:
        # the snapshot degrades one countdown, never the section.
        pass_gap_s = None
    try:
        drive_view = drivestate.drive_status(
            now=now,
            max_starts=resolved["drive.max_starts_per_day"],
            journal_path=drivestate.journal_path(),
            pause_path=drivestate.pause_path(),
            hard_pause_path=drivestate.hard_pause_path(),
            freeze_path=freeze.freeze_path(),
            day_path=drivestate.day_path(),
            lock_path=drivestate.lock_path(),
            period_s=pass_gap_s,
        )
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        drive_view = exc
    try:
        events_view = coordevents.unresolved()
    except Exception as exc:  # noqa: BLE001 - a broken queue reads unknown, never fatal
        events_view = exc
    try:
        doctor_view = doctorrecord.load_last_checks()
    except Exception as exc:  # noqa: BLE001 - a broken record reads unknown, never fatal
        doctor_view = exc
    try:
        board_titles = default_board_titles()
    except Exception:  # noqa: BLE001 - titles degrade to null, like the old UI
        board_titles = None
    try:
        from korapy.github import budget as github_budget_mod

        github_view = github_budget_mod.load()
        github_pacing = github_budget_mod.cooldown_remaining()
    except Exception:  # noqa: BLE001 - a bad cache reads as no reading, never fatal
        github_view = None
        github_pacing = 0.0
    pressure, pressure_notes = resources.read_pressure()
    notes = list(pressure_notes)
    repo_maps = None
    project_shares = None
    unit_tickets = None
    if isinstance(registered, Exception):
        resources_view = registered
    else:
        try:
            project_shares = (
                projects.share_rows(registered, total_cap=resolved["admission.total_cap"])
                if registered
                else None
            )
        except Exception:  # noqa: BLE001 - unreadable shares hide the key, never the card
            project_shares = None
        try:
            repo_maps = default_repo_maps(registered)
        except Exception:  # noqa: BLE001 - the title join degrades to same-spelled rows
            repo_maps = None
        own_prefix = resolved["agents.unit_prefix"]
        local = next(
            (entry.name for entry in registered if entry.unit_prefix == own_prefix),
            own_prefix,
        )
        try:
            listing = resources.live_units_by_owner(
                [(entry.name, entry.unit_prefix) for entry in registered],
                local,
                own_prefix,
                units.list_units,
            )
        except Exception as exc:  # noqa: BLE001 - an unread listing charges nothing, noted
            notes.append(f"units listing unreadable: {error_text(exc)}")
            listing = {}
        try:
            unit_tickets = default_live_unit_tickets(registered, listing)
        except Exception:  # noqa: BLE001 - an unread join reads the registry alone, never worse
            unit_tickets = None
        try:
            resources_view = resources_section(
                registry_view,
                host,
                limits,
                pressure,
                notes,
                default_measured,
                live_by_owner=listing,
                project_names=[entry.name for entry in registered],
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
            resources_view = exc
    try:
        holds_view = collect_holds_view(resolved, repo_maps)
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        holds_view = exc
    try:
        unpushed_by_key = default_unpushed_by_key(registry_view, repo_maps)
    except Exception:  # noqa: BLE001 - without counts every row reads heartbeat-only
        unpushed_by_key = None
    try:
        transcript_ages = default_transcript_ages(registry_view, unit_tickets, now, host)
    except Exception:  # noqa: BLE001 - without times every row reads heartbeat-only
        transcript_ages = None
    try:
        tickets_view = tickets.build_section(
            now=now,
            **tickets.gather(now=now, drive_view=drive_view),
        )
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        tickets_view = exc
    try:
        projects_view = [
            {"name": name, "mode": mode}
            for name, mode in sorted(projects.project_modes(projects.load_all()).items())
        ]
    except Exception as exc:  # noqa: BLE001 - without names the lanes show counts only
        projects_view = exc
    try:
        needsyou_view = needsyou.gather(
            now=now,
            answered_max_age_s=resolved["drive.answered_max_age_s"],
        )
    except Exception as exc:  # noqa: BLE001 - one broken reader must not break the rest
        needsyou_view = exc
    try:
        from korapy import mergerefusals

        refusals_view = mergerefusals.load()
    except Exception as exc:  # noqa: BLE001 - a broken record reads unknown, never fatal
        refusals_view = exc
    try:
        refusal_max_age_s = resolved["merge.refusal_max_age_s"]
    except Exception:  # noqa: BLE001 - an unregistered key reads the default window
        refusal_max_age_s = None
    try:
        from korapy import shipgate

        ship_view = shipgate.load()
    except Exception as exc:  # noqa: BLE001 - a broken record reads unknown, never fatal
        ship_view = exc
    try:
        ship_cooldown = resolved["ship.cooldown_s"]
    except Exception:  # noqa: BLE001 - an unregistered key reads the default window
        ship_cooldown = None
    try:
        ship_max_load = resolved["admission.max_load_factor"]
    except Exception:  # noqa: BLE001 - an unregistered key leaves the verdict unknown
        ship_max_load = None
    try:
        from korapy import uireview

        if isinstance(repo_maps, dict):
            pairs = [
                (short, tracker)
                for shorts in repo_maps.values()
                if isinstance(shorts, dict)
                for short, tracker in shorts.items()
            ]
        else:
            pairs = []
        if isinstance(tickets_view, Exception):
            raise tickets_view
        uireview_view = uireview.collect_waiting(tickets_view, pairs=pairs)
    except Exception as exc:  # noqa: BLE001 - a broken read pages unknown, never fatal
        uireview_view = exc
    return {
        "now": now,
        "host": host,
        "registry_view": registry_view,
        "quota_view": quota_view,
        "settings": plain,
        "usage_fn": shutil.disk_usage,
        "drive_view": drive_view,
        "resources_view": resources_view,
        "tickets_view": tickets_view,
        "projects_view": projects_view,
        "events_view": events_view,
        "doctor_view": doctor_view,
        "board_titles": board_titles,
        "repo_maps": repo_maps,
        "project_shares": project_shares,
        "github_view": github_view,
        "github_pacing": github_pacing,
        "holds_view": holds_view,
        "needsyou_view": needsyou_view,
        "stale_s": cfg["stale_s"],
        "quota_low_pct": low_pct,
        "unit_trees": unit_trees,
        "ops_root": ops_root,
        "unit_tickets": unit_tickets,
        "mergerefusals_view": refusals_view,
        "merge_refusal_max_age_s": refusal_max_age_s,
        "shipgate_view": ship_view,
        "ship_cooldown_s": ship_cooldown,
        "ship_max_load_factor": ship_max_load,
        "uireview_view": uireview_view,
        "unpushed_by_key": unpushed_by_key,
        "transcript_ages": transcript_ages,
    }


def cmd_snapshot(args: argparse.Namespace) -> int:
    """Run the `snapshot` verb."""
    from korapy import admission, paths, settings

    try:
        kwargs = collect_kwargs()
    except (settings.SettingsError, paths.PathError, admission.LimitsError) as err:
        _err(str(err))
        return USAGE
    doc = build(**kwargs)
    if _all_failed(doc):
        _err("nothing to report: every section failed")
        return UNREACHABLE
    if args.json:
        print(json.dumps(doc))
    else:
        _show(doc)
    return OK


def add_parser(sub) -> None:
    """Register `snapshot` on the top-level subparsers."""
    p = sub.add_parser(
        "snapshot",
        help="one read-only view of the host: agents, agents_summary, quota, capacity, resources, disks, drive, github, tickets, pipeline, projects, needs_you, attention, plan, holds and limits",
    )
    p.add_argument("--json", action="store_true", help="print the stable machine-readable document")
    p.set_defaults(func=cmd_snapshot)
