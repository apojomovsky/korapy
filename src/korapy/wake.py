"""The coordinator wake: the pure decide and the `--check` reader.

Docs/29 (T1) and ticket 2264. The waker is cheap by construction: one
periodic check reads local state (the event queue, the agent
registry, the board store) plus, for the project's own repositories,
the tracker's open pull requests and the forge's default-branch
reading, then the pure `decide` maps that snapshot onto one verdict
(`awake`, `asleep`, `parked-empty`, `parked-human`), and the CLI verb
records the verdict in the wake state file. No agent launch and no
model call happens on any check path: only a firing check wakes a
coordinator. A remote-backed signal that cannot be read (GitHub
unreachable, a corrupt store) is reported as `unreadable`, never as
clear, so a blind check wakes instead of sleeping. The quiet-path
test fails on any call through a refusing launch fake, so the check
can never grow a launch unnoticed.
"""

import contextlib
import datetime
import json
import os
import tempfile

from korapy import paths, settings

#: Seconds a waiting pipeline stage (`in_review`, `sent_back`,
#: `verdict_ready`, `merging`, `needs_design`) may sit with no advance
#: before the check wakes. Doc 22 owns the name; the wake reads it
#: through the same setting, never a second copy.
DEFAULT_STAGE_AGE_S = 86400

#: Seconds a quota or budget block may refuse starts before the check
#: wakes, so a transient refusal never wakes but a day-long one does.
DEFAULT_BLOCK_AGE_S = 3600

#: Seconds between digests: a wake even when quiet, so silence stays
#: detectable.
DEFAULT_DIGEST_EVERY_S = 21600

#: Seconds an agent may sit with no heartbeat before the check wakes:
#: a silent, idle agent past this reads as stalled, never as working.
DEFAULT_AGENT_QUIET_S = 1800

#: Seconds an open pull request with no live agent may sit idle before
#: the check wakes. A failing check or a merge conflict wakes at once,
#: with no age limit: red is red (docs/35, section 1).
DEFAULT_PR_IDLE_S = 7200

#: Seconds a ticket may wait on the maintainer's decision before the
#: check wakes.
DEFAULT_DECISION_WAIT_S = 86400

#: Seconds a released ticket may sit with nothing started before the
#: check wakes.
DEFAULT_UNSTARTED_S = 86400

#: Seconds a handled event may sit unacknowledged before the check
#: wakes.
DEFAULT_EVENT_ACK_S = 86400


def _positive_int(value):
    """One configured wake bound for the settings layer: a positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"must be a positive integer, not {value!r}")
    return value


settings.register(
    "coord.block_age_s",
    int,
    DEFAULT_BLOCK_AGE_S,
    "seconds a quota or budget block may refuse starts before the wake fires",
    check=_positive_int,
)
settings.register(
    "coord.digest_every",
    int,
    DEFAULT_DIGEST_EVERY_S,
    "seconds between coordinator digests when quiet (a wake even with no triggers)",
    check=_positive_int,
)
settings.register(
    "coord.agent_quiet_s",
    int,
    DEFAULT_AGENT_QUIET_S,
    "seconds an agent may sit with no heartbeat before the wake fires",
    check=_positive_int,
)
settings.register(
    "coord.pr_idle_s",
    int,
    DEFAULT_PR_IDLE_S,
    "seconds an open pull request with no live agent may sit idle before the wake fires",
    check=_positive_int,
)
settings.register(
    "coord.decision_wait_s",
    int,
    DEFAULT_DECISION_WAIT_S,
    "seconds a ticket may wait on the maintainer's decision before the wake fires",
    check=_positive_int,
)
settings.register(
    "coord.unstarted_s",
    int,
    DEFAULT_UNSTARTED_S,
    "seconds a released ticket may sit with nothing started before the wake fires",
    check=_positive_int,
)
settings.register(
    "coord.event_ack_s",
    int,
    DEFAULT_EVENT_ACK_S,
    "seconds a handled event may sit unacknowledged before the wake fires",
    check=_positive_int,
)

#: The wake state file name. It lives beside the lease, the journal and
#: the event queue, under the project's `coord/` directory.
WAKE_NAME = "wake.json"

#: Wake state schema version, written with every check.
SCHEMA_VERSION = 1

#: Verdicts, in the order `decide` evaluates them (docs/29, section 5):
#: triggers first, then work remaining, then the maintainer-blocked
#: park, then the empty park. The blocked park reads before the empty
#: one on purpose: an empty fleet blocked on the maintainer must read
#: `parked: waiting on you` with its notify-once, not silence.
AWAKE, ASLEEP, PARKED_HUMAN, PARKED_EMPTY = (
    "awake",
    "asleep",
    "parked-human",
    "parked-empty",
)

#: The seven trigger kinds (docs/29, section 2), one per verdict entry.
TRIGGER_EVENTS = "unresolved-events"
TRIGGER_STALE = "stale-stage"
TRIGGER_STUCK = "stuck"
TRIGGER_BLOCK = "block-aged"
TRIGGER_UPGRADE = "upgrade-due"
TRIGGER_DESIGN = "design-waiting"
TRIGGER_DIGEST = "digest-due"

#: The ticket-2264 signal kinds, evaluated after the seven above, in
#: this order. A failing check or a merge conflict wakes at once; the
#: default branch wakes on red with no age limit (docs/35, section 1:
#: a failed job in a run still in progress counts as red); every other
#: kind carries its limit from the settings above.
TRIGGER_AGENT = "agent-stale"
TRIGGER_PR = "pr-attention"
TRIGGER_BRANCH = "branch-red"
TRIGGER_DECISION = "decision-waiting"
TRIGGER_UNSTARTED = "unstarted"
TRIGGER_UNACKED = "event-unacked"

#: A signal that could not be read (GitHub unreachable, a corrupt
#: store): reported as `unreadable`, never as clear, so a blind check
#: wakes instead of sleeping.
TRIGGER_UNREADABLE = "unreadable"

#: Waiting pipeline stages that may wake (docs/29, section 2). A row in
#: any other stage never counts as stale: the feeder owns no filtering,
#: so `decide` allowlists here.
STALE_STAGES = frozenset({"in_review", "sent_back", "verdict_ready", "merging", "needs_design"})


def empty_snapshot():
    """A snapshot with nothing to judge: the quiet baseline."""
    return {
        "events": [],
        "waiting": [],
        "stuck": [],
        "block": None,
        "upgrade": None,
        "designs": [],
        "digest_due": False,
        "live_agents": 0,
        "startable": 0,
        "blocked": [],
        "agents": [],
        "prs": [],
        "branch_jobs": [],
        "decisions": [],
        "unstarted": [],
        "unacked": [],
        "unreadable": [],
    }


def _age_s(row, key="age_s"):
    """A row's age in seconds, or 0.0 when it is missing or unparsable.

    An unparsable age never wakes: triggers need positive evidence, so
    garbage reads as young, never as stale.
    """
    try:
        return float(row.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _refs(rows):
    """The refs of trigger rows, in snapshot order."""
    return [str(row.get("ref") or "") for row in rows if row.get("ref")]


def _branch_job_name(row):
    """One branch-job row as `ref (conclusion, short-sha) run-url`.

    The ref already carries the job (`repo workflow/check`); the
    conclusion, the short head SHA and the run URL ride in the detail
    because the verdict keeps only refs and details. Blanks drop out,
    so a repo-level row still reads as just its repository.
    """
    ref = str(row.get("ref") or "")
    bits = []
    if row.get("conclusion"):
        bits.append(str(row.get("conclusion")))
    head = str(row.get("head_sha") or "")
    if head:
        bits.append(head[:7])
    name = ref + (f" ({', '.join(bits)})" if bits else "")
    url = str(row.get("run_url") or "")
    return f"{name} {url}".rstrip() if url else name


def _pr_cause(row, pr_idle_s):
    """Why one pull-request row needs attention, or None when it does not.

    A failing check or a merge conflict fires at once; an idle pull
    request fires only past its limit and only with neither a live
    agent nor a held board claim on its ticket. Anything unreadable
    reads as no cause: the reader reports what it could not read as
    `unreadable` instead.
    """
    if not isinstance(row, dict) or not row.get("ref"):
        return None
    if str(row.get("checks") or "") == "failing":
        return "failing checks"
    if row.get("conflict"):
        return "merge conflict"
    if not row.get("has_agent") and _age_s(row) >= pr_idle_s:
        return f"no agent for {_age_s(row):.0f}s"
    return None


def _aged_rows(snapshot, key, limit_s, age_key="age_s"):
    """Rows of `snapshot[key]` past their age limit, in snapshot order.

    A row without a ref never fires, and a missing or unparsable age
    reads as young: triggers need positive evidence.
    """
    return [
        row
        for row in (snapshot.get(key) or [])
        if isinstance(row, dict) and row.get("ref") and _age_s(row, age_key) >= limit_s
    ]


def decide(
    snapshot,
    *,
    stage_age_s=DEFAULT_STAGE_AGE_S,
    block_age_s=DEFAULT_BLOCK_AGE_S,
    agent_quiet_s=DEFAULT_AGENT_QUIET_S,
    pr_idle_s=DEFAULT_PR_IDLE_S,
    decision_wait_s=DEFAULT_DECISION_WAIT_S,
    unstarted_s=DEFAULT_UNSTARTED_S,
    event_ack_s=DEFAULT_EVENT_ACK_S,
):
    """One verdict over the already-read local facts (pure).

    `snapshot` is plain data (see `empty_snapshot`); the thresholds
    come from the settings of the same names. Every trigger kind fires
    at most once, carrying its evidence; the first matching verdict in
    section 5 order wins.
    """
    snapshot = snapshot or {}
    triggers = []

    events = [
        row for row in (snapshot.get("events") or []) if isinstance(row, dict) and row.get("ref")
    ]
    if events:
        triggers.append(
            {
                "kind": TRIGGER_EVENTS,
                "refs": _refs(events),
                "detail": f"{len(events)} unresolved coordinator event(s): "
                + ", ".join(_refs(events)),
            }
        )

    stale = [
        row
        for row in (snapshot.get("waiting") or [])
        if isinstance(row, dict)
        and row.get("ref")
        and row.get("stage") in STALE_STAGES
        and _age_s(row) >= stage_age_s
    ]
    if stale:
        stale_names = ", ".join(f"{row.get('ref')} ({row.get('stage')})" for row in stale)
        triggers.append(
            {
                "kind": TRIGGER_STALE,
                "refs": _refs(stale),
                "detail": f"{len(stale)} waiting stage(s) past {stage_age_s}s: {stale_names}",
            }
        )

    stuck = [
        row for row in (snapshot.get("stuck") or []) if isinstance(row, dict) and row.get("ref")
    ]
    if stuck:
        triggers.append(
            {
                "kind": TRIGGER_STUCK,
                "refs": _refs(stuck),
                "detail": f"{len(stuck)} stuck ticket(s): " + ", ".join(_refs(stuck)),
            }
        )

    block = snapshot.get("block")
    if not isinstance(block, dict):
        block = {}
    if block.get("blocked") and _age_s(block) >= block_age_s:
        triggers.append(
            {
                "kind": TRIGGER_BLOCK,
                "refs": [],
                "detail": f"starts refused for {_age_s(block):.0f}s: {block.get('detail') or ''}".rstrip(),
            }
        )

    upgrade = snapshot.get("upgrade")
    if (
        isinstance(upgrade, dict)
        and upgrade.get("current") is not None
        and upgrade.get("merged") is not None
        and str(upgrade.get("current")) != str(upgrade.get("merged"))
    ):
        triggers.append(
            {
                "kind": TRIGGER_UPGRADE,
                "refs": [],
                "detail": f"tool {upgrade.get('current')} predates merged {upgrade.get('merged')}",
            }
        )

    designs = [
        row for row in (snapshot.get("designs") or []) if isinstance(row, dict) and row.get("ref")
    ]
    if designs:
        triggers.append(
            {
                "kind": TRIGGER_DESIGN,
                "refs": _refs(designs),
                "detail": f"{len(designs)} design(s) awaiting approval: "
                + ", ".join(_refs(designs)),
            }
        )

    if snapshot.get("digest_due"):
        triggers.append({"kind": TRIGGER_DIGEST, "refs": [], "detail": "digest cadence landed"})

    stale_agents = _aged_rows(snapshot, "agents", agent_quiet_s, age_key="quiet_s")
    if stale_agents:
        names = ", ".join(
            f"{row.get('ref')} (quiet {_age_s(row, 'quiet_s'):.0f}s, age {_age_s(row):.0f}s)"
            for row in stale_agents
        )
        triggers.append(
            {
                "kind": TRIGGER_AGENT,
                "refs": _refs(stale_agents),
                "detail": f"{len(stale_agents)} stale agent(s) quiet past "
                f"{agent_quiet_s}s: {names}",
            }
        )

    needy_prs = [
        (row, _pr_cause(row, pr_idle_s))
        for row in (snapshot.get("prs") or [])
        if isinstance(row, dict) and row.get("ref")
    ]
    needy_prs = [(row, cause) for row, cause in needy_prs if cause]
    if needy_prs:
        names = ", ".join(f"{row.get('ref')} ({cause})" for row, cause in needy_prs)
        triggers.append(
            {
                "kind": TRIGGER_PR,
                "refs": [str(row.get("ref")) for row, _ in needy_prs],
                "detail": f"{len(needy_prs)} pull request(s) need attention: {names}",
            }
        )

    branch_jobs = [
        row
        for row in (snapshot.get("branch_jobs") or [])
        if isinstance(row, dict) and row.get("ref")
    ]
    if branch_jobs:
        triggers.append(
            {
                "kind": TRIGGER_BRANCH,
                "refs": _refs(branch_jobs),
                "detail": f"{len(branch_jobs)} failed branch job(s): "
                + ", ".join(_branch_job_name(row) for row in branch_jobs),
            }
        )

    decisions = _aged_rows(snapshot, "decisions", decision_wait_s)
    if decisions:
        names = ", ".join(f"{row.get('ref')} ({_age_s(row):.0f}s)" for row in decisions)
        triggers.append(
            {
                "kind": TRIGGER_DECISION,
                "refs": _refs(decisions),
                "detail": f"{len(decisions)} ticket(s) waiting on a decision past "
                f"{decision_wait_s}s: {names}",
            }
        )

    unstarted = _aged_rows(snapshot, "unstarted", unstarted_s)
    if unstarted:
        names = ", ".join(f"{row.get('ref')} ({_age_s(row):.0f}s)" for row in unstarted)
        triggers.append(
            {
                "kind": TRIGGER_UNSTARTED,
                "refs": _refs(unstarted),
                "detail": f"{len(unstarted)} released ticket(s) with nothing started past "
                f"{unstarted_s}s: {names}",
            }
        )

    unacked = _aged_rows(snapshot, "unacked", event_ack_s)
    if unacked:
        names = ", ".join(f"{row.get('ref')} ({_age_s(row):.0f}s)" for row in unacked)
        triggers.append(
            {
                "kind": TRIGGER_UNACKED,
                "refs": _refs(unacked),
                "detail": f"{len(unacked)} handled event(s) never acknowledged past "
                f"{event_ack_s}s: {names}",
            }
        )

    unreadable = [
        row
        for row in (snapshot.get("unreadable") or [])
        if isinstance(row, dict) and (row.get("source") or row.get("ref"))
    ]
    if unreadable:
        names = ", ".join(
            f"{row.get('source') or row.get('ref')}"
            + (f": {row.get('detail')}" if row.get("detail") else "")
            for row in unreadable
        )
        triggers.append(
            {
                "kind": TRIGGER_UNREADABLE,
                "refs": [str(row.get("source") or row.get("ref")) for row in unreadable],
                "detail": f"{len(unreadable)} signal(s) unreadable, never clear: {names}",
            }
        )

    if triggers:
        return {"state": AWAKE, "triggers": triggers}

    def _count(key):
        try:
            return int(snapshot.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    if _count("live_agents") > 0 or _count("startable") > 0:
        return {
            "state": ASLEEP,
            "reason": "work remains and nothing needs judging",
        }

    blocked = [
        row for row in (snapshot.get("blocked") or []) if isinstance(row, dict) and row.get("ref")
    ]
    if blocked:
        return {
            "state": PARKED_HUMAN,
            "reason": "blocked on the maintainer: " + ", ".join(_refs(blocked)),
        }

    return {"state": PARKED_EMPTY, "reason": "nothing to watch"}


def wake_path(root=None):
    """Wake state file path under the project root."""
    from korapy.coord import LEASE_DIRNAME, project_root

    base = root if root is not None else project_root()
    return os.path.join(base, LEASE_DIRNAME, WAKE_NAME)


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_time(value):
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def read_state(root=None):
    """The last recorded wake state, or None when no check ran yet."""
    try:
        with open(wake_path(root), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_state(state, root=None):
    path = wake_path(root)
    paths.ensure_dir(os.path.dirname(path))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".wake-")
    try:
        with paths.open_fd(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _local_events(root):
    """Unresolved event rows as trigger facts (pure local read)."""
    from korapy import coordevents

    return [
        {
            "kind": row.get("kind") or "",
            "ref": row.get("ref") or "",
            "evidence": row.get("evidence") or "",
        }
        for row in coordevents.unresolved(root=root)
    ]


def _local_fleet(root, now=None, entries=None):
    """Live agents of this project, from the host registry (pure local read).

    Only entries whose ticket names this project count: an entry
    without a ticket is host-level (quiet, lost, ended) and never
    keeps this project's check awake. Ended entries never count even
    beside a recycled pid, through the same liveness the agent rows
    and the live-ticket keys read. The project name is the root's
    basename: roots always come from `coord.project_root`
    (`<state>/projects/<name>`). Startable tickets have no local
    reader yet (the pipeline records land with a later ticket), so
    they read 0 here and `decide` still sees the field. `entries`
    reuses one already-loaded registry read; None loads it here.
    """
    from korapy import registry

    live = 0
    for entry in entries if entries is not None else _agent_entries(root):
        if entry.get("ended_at") is not None:
            continue
        if registry.pid_alive(entry.get("pid")):
            live += 1
    return {"live_agents": live, "startable": 0}


def read_snapshot(root=None, *, now=None, events_fn=None, fleet_fn=None, remote_fn=None):
    """The check's snapshot over already-read local facts.

    `events_fn` and `fleet_fn` default to the local readers above;
    `remote_fn` feeds the older tracker-backed fields (`waiting`,
    `stuck`, `block`, `upgrade`, `designs`, `blocked`); it returns a
    partial snapshot merged over the quiet defaults. The 2264
    signals ride beside it through `run_check`'s own seams
    (`read_remote`), never through this function.
    """
    snapshot = empty_snapshot()
    snapshot["events"] = (events_fn or _local_events)(root)
    fleet = (fleet_fn or _local_fleet)(root, now)
    if not isinstance(fleet, dict):
        raise settings.SettingsError(
            f"wake fleet reader returned {type(fleet).__name__}, not a mapping"
        )
    snapshot["live_agents"] = fleet.get("live_agents", 0)
    snapshot["startable"] = fleet.get("startable", 0)
    if remote_fn is not None:
        extra = remote_fn(root)
        if extra is None:
            extra = {}
        if not isinstance(extra, dict):
            raise settings.SettingsError(
                f"wake remote reader returned {type(extra).__name__}, not a mapping"
            )
        for key, value in extra.items():
            if key in snapshot:
                snapshot[key] = value
    return snapshot


#: Pull-request listing calls one repository's open-pull read may spend.
PR_INDEX_MAX_CALLS = 10

#: Open pull requests one repository's check may assess. Past the cap
#: the remainder reads as `unreadable`: a truncated listing never
#: reports the unseen pull requests as clear.
PRS_PER_REPO_CAP = 20


def _unreadable(source, err):
    """One `unreadable` row: what could not be read, and why."""
    return {"source": str(source), "detail": f"{type(err).__name__}: {err}"}


def _field(row, name, default=None):
    """One field of a store row, whether a mapping or an object."""
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _project_name(root):
    """The project a state root belongs to: its basename."""
    return os.path.basename(os.path.normpath(root))


def _agent_entries(root):
    """Registry entries holding this project's tickets, oldest first."""
    from korapy import registry

    project = _project_name(root)
    try:
        entries = registry.load_all()
    except OSError:
        return []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("ticket"), dict)
        and entry.get("ticket", {}).get("project") == project
    ]


def _agent_rows_fn(root, now_epoch, entries=None):
    """Live agents of this project with their quiet and run ages.

    `entries` reuses one already-loaded registry read; None loads it here.

    One row per live entry: `ref` names the ticket (`repo#number`),
    or the agent id when a project-tagged entry carries no repo and
    number. Unticketed entries never list: without a ticket nothing
    attributes them to this project, exactly like `_local_fleet`.
    Ended and dead entries never list: they are gone, not quiet.
    Raises on an unreadable registry; the caller reports that as
    `unreadable`.
    """
    from korapy import registry

    rows = []
    for entry in entries if entries is not None else _agent_entries(root):
        if entry.get("ended_at") is not None:
            continue
        if not registry.pid_alive(entry.get("pid")):
            continue
        ticket = entry.get("ticket") or {}
        repo, number = ticket.get("repo"), ticket.get("number")
        if repo and number:
            ref = f"{repo}#{number}"
        else:
            ref = f"agent:{entry.get('id') or '?'}"
        last = entry.get("last_seen") or entry.get("started_at") or 0
        started = entry.get("started_at") or 0
        try:
            quiet_s = max(0.0, float(now_epoch) - float(last)) if last else 0.0
            age_s = max(0.0, float(now_epoch) - float(started)) if started else 0.0
        except (TypeError, ValueError):
            quiet_s, age_s = 0.0, 0.0
        rows.append({"ref": ref, "quiet_s": quiet_s, "age_s": age_s})
    return rows


def _live_ticket_keys(root, entries=None):
    """`{(repo, number)}` with a live agent on this project.

    `entries` reuses one already-loaded registry read; None loads
    it here.
    """
    from korapy import registry

    keys = set()
    for entry in entries if entries is not None else _agent_entries(root):
        if entry.get("ended_at") is not None:
            continue
        if not registry.pid_alive(entry.get("pid")):
            continue
        key = registry.ticket_of(entry)
        if key is not None:
            keys.add(key)
    return keys


def _held_ticket_keys(items):
    """`{(repo, number)}` the loop holds through a board claim (pure).

    A claimed ticket reads as attended even with no registry row: a
    worker unit can hold a ticket the registry never recorded, and
    the loop releases a dead worker's claim on its next pass, so a
    persisting claim reads as work in progress, never as
    abandonment. The idle pull-request signal joins these keys with
    the live-agent keys. An unreadable store leaves them empty, so
    the check fires rather than trusts a claim it could not read.
    """
    held = set()
    for item in items or ():
        repo, number = _field(item, "repo"), _field(item, "number")
        if repo and number and _field(item, "agent"):
            held.add((repo, number))
    return held


def _default_store_items():
    """Cached board items across all repos, or [] when never synced.

    The store file's absence reads as no rows, never as an error: a
    project the drive never synced has nothing released. Anything else
    unreadable raises, and the caller reports it as `unreadable`.
    """
    from korapy import board

    if not os.path.exists(board.db_path()):
        return []
    with board.open_store() as store:
        return list(store.items())


def _default_events_rows(root):
    """Every event-queue row, resolved or not, oldest first."""
    from korapy import coordevents

    return coordevents.list_events(root=root, include_resolved=True)


def _store_signal_rows(items, repos, now_epoch, *, ready_label, hold_label):
    """`(decisions, unstarted)` over cached board items (pure).

    Decisions are open `needs-decision` rows; unstarted rows are open,
    released (the ready label when the project names one, else every
    open row), neither held nor waiting on a decision, with no claim
    and outside operator care. Each carries its idle age off the
    tracker's update stamp; a missing stamp reads as young.
    """
    from korapy.tracker import NEEDS_DECISION

    decisions, unstarted = [], []
    for item in items or ():
        repo, number = _field(item, "repo"), _field(item, "number")
        if not repo or not number:
            continue
        if repos and repo not in repos:
            continue
        if _field(item, "state") != "open":
            continue
        labels = _field(item, "labels") or []
        if not isinstance(labels, list):
            labels = []
        ref = f"{repo}#{number}"
        updated = _field(item, "tracker_updated_at") or 0
        try:
            age_s = max(0.0, float(now_epoch) - float(updated)) if updated else 0.0
        except (TypeError, ValueError):
            age_s = 0.0
        if NEEDS_DECISION in labels:
            decisions.append({"ref": ref, "age_s": age_s})
            continue
        released = not ready_label or ready_label in labels
        claimed = bool(_field(item, "agent"))
        if released and hold_label not in labels and not claimed and not _field(item, "external"):
            unstarted.append({"ref": ref, "age_s": age_s})
    return decisions, unstarted


def _unacked_rows(rows, now_epoch):
    """Handled-but-never-acknowledged event rows (pure).

    A resolved row whose cause went away (`gone`) or moved on
    (`stale`) without an `ack` still waits for someone to own it;
    the ack itself is the acknowledgment. Each carries its age off
    the resolved stamp; an unparsable stamp reads as young.
    """
    from korapy.coordevents import resolved_at_epoch

    out = []
    for row in rows or ():
        if not isinstance(row, dict) or not row.get("ref"):
            continue
        if not row.get("resolved_at") or row.get("resolved_by") == "ack":
            continue
        at = resolved_at_epoch(row.get("resolved_at"))
        age_s = max(0.0, float(now_epoch) - at) if at else 0.0
        out.append({"ref": str(row.get("ref")), "age_s": age_s})
    return out


def _pr_rows_for_repo(repo, tracker, forge, live_keys, now_epoch, unreadable):
    """One signal row per open pull request on `repo` (thin seam calls).

    Failing checks and merge conflicts are read off the forge's pull
    request; idleness off the tracker item's update stamp with the
    attended set (live agents joined with held board claims, so a
    worker-held ticket never reads as abandoned). Anything a seam
    cannot answer lands an `unreadable` row instead of a guess,
    never a quiet row.
    """
    rows = []
    try:
        index = tracker.pulls_index(repo, PR_INDEX_MAX_CALLS)
    except Exception as err:
        unreadable.append(_unreadable(f"{repo} pulls", err))
        return rows
    by_issue = getattr(index, "by_issue", None) or {}
    seen = set()
    for items in by_issue.values():
        for item in items or ():
            number = item.number if hasattr(item, "number") else None
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            seen.add(number)
    numbers = sorted(seen)
    if not getattr(index, "complete", True):
        unreadable.append(
            {"source": f"{repo} pulls", "detail": "listing truncated: unseen pulls unproven"}
        )
    if len(numbers) > PRS_PER_REPO_CAP:
        unreadable.append(
            {
                "source": f"{repo} pulls",
                "detail": f"{len(numbers) - PRS_PER_REPO_CAP} pull(s) past the per-repo "
                "cap unchecked",
            }
        )
        numbers = numbers[:PRS_PER_REPO_CAP]
    by_number = {}
    for items in by_issue.values():
        for item in items or ():
            number = getattr(item, "number", None)
            if isinstance(number, bool) or not isinstance(number, int):
                continue
            if number in numbers and number not in by_number:
                by_number[number] = item
    for number in numbers:
        if forge is None:
            unreadable.append(
                {"source": f"{repo}#{number}", "detail": "checks unreadable: no forge reader"}
            )
            continue
        try:
            pr = forge.pull_request(repo, number)
        except Exception as err:
            unreadable.append(_unreadable(f"{repo}#{number}", err))
            continue
        checks = getattr(pr, "checks_state", "") or ""
        merge_state = getattr(pr, "merge_state", "") or ""
        item = by_number.get(number)
        updated = 0
        if item is not None:
            updated = getattr(item, "updated_at", 0) or getattr(item, "created_at", 0) or 0
        try:
            age_s = max(0.0, float(now_epoch) - float(updated)) if updated else 0.0
        except (TypeError, ValueError):
            age_s = 0.0
        rows.append(
            {
                "ref": f"{repo}#{number}",
                "checks": str(checks),
                "conflict": str(merge_state).lower() == "dirty",
                "has_agent": (repo, number) in (live_keys or set()),
                "age_s": age_s,
            }
        )
    return rows


def _branch_job_rows(repo, forge, partial, unreadable):
    """One row per failed check behind a red default branch (thin seam).

    A forge with `branch_checks` names each failing job (its workflow
    or app, check, head SHA, run URL and conclusion); without it the
    row names only the repository, as before. A red listing with no
    failed checks is a status-red head with green runs, so the row
    still names the repository: the break is proven even when no job
    identifies it. An unreadable enumeration keeps the proven red row
    and reports the enumeration as `unreadable` instead of guessing;
    a truncated enumeration reports what it saw plus the truncation,
    never a quiet row. Every row stamps the read itself fresh: the
    seam reports no age, so the signal fires with no age limit.
    """

    def _fallback():
        partial["branch_jobs"].append({"ref": repo, "check": "default-branch", "age_s": 0.0})

    def _broken(detail):
        unreadable.append({"source": f"{repo} branch", "detail": detail})

    from korapy import forge as forge_iface

    checks_fn = getattr(forge, "branch_checks", None)
    if checks_fn is None:
        _fallback()
        return
    try:
        result = checks_fn(repo)
    except Exception as err:
        _broken(f"{type(err).__name__}: {err}")
        _fallback()
        return
    if not isinstance(result, forge_iface.BranchChecks):
        _broken(f"reader returned {type(result).__name__}")
        _fallback()
        return
    checks = getattr(result, "checks", None)
    if not isinstance(checks, (list, tuple)):
        _broken(f"reader returned {type(checks).__name__}")
        _fallback()
        return
    rows = []
    for check in checks:
        if (
            not isinstance(check, forge_iface.BranchCheck)
            or not check.workflow
            or not check.check
            or not check.head_sha
            or not check.run_url
            or not check.conclusion
        ):
            _broken("branch check answer is unusable")
            _fallback()
            return
        rows.append(
            {
                "ref": f"{repo} {check.workflow}/{check.check}",
                "check": check.check,
                "workflow": check.workflow,
                "head_sha": check.head_sha,
                "run_url": check.run_url,
                "conclusion": check.conclusion,
                "age_s": 0.0,
            }
        )
    if rows:
        partial["branch_jobs"].extend(rows)
    else:
        _fallback()
    if not result.complete:
        _broken("listing truncated: unseen checks unproven")


def read_remote(
    root=None,
    repos=(),
    *,
    now=None,
    tracker_factory=None,
    forge_factory=None,
    store_fn=None,
    events_fn=None,
    agent_rows_fn=None,
    live_keys=(),
    ready_label="",
    hold_label=None,
):
    """The 2264 signal rows over injectable seams (thin, fail-closed).

    Every seam is optional: a missing seam skips its signal quietly,
    exactly like `remote_fn=None` skips the older remote fields, so
    the quiet path stays quiet. Every seam failure lands an
    `unreadable` row instead, never a quiet row: a signal that cannot
    be read is reported as unreadable, never as clear. Returns a
    partial snapshot with the seven new keys, merged over the quiet
    defaults by the caller. A None `hold_label` reads as the
    tracker's hold label, never a second literal. Held board claims
    join the live-agent keys for pull-request idleness, read off the
    same store items, so no extra seam is needed.
    """
    import time

    from korapy.tracker import HOLD_LABEL

    if hold_label is None:
        hold_label = HOLD_LABEL
    now_epoch = now if now is not None else time.time()
    try:
        now_epoch = float(now_epoch)
    except (TypeError, ValueError):
        now_epoch = time.time()
    partial = {
        "agents": [],
        "prs": [],
        "branch_jobs": [],
        "decisions": [],
        "unstarted": [],
        "unacked": [],
        "unreadable": [],
    }
    unreadable = partial["unreadable"]
    repos = [repo for repo in (repos or ()) if repo]

    if agent_rows_fn is not None:
        try:
            rows = agent_rows_fn(root, now_epoch)
        except Exception as err:
            unreadable.append(_unreadable("agents", err))
            rows = None
        if rows is None:
            pass
        elif not isinstance(rows, list):
            unreadable.append(
                {"source": "agents", "detail": f"reader returned {type(rows).__name__}"}
            )
        else:
            partial["agents"] = [row for row in rows if isinstance(row, dict) and row.get("ref")]

    if repos and tracker_factory is None:
        for repo in repos:
            unreadable.append({"source": f"{repo} pulls", "detail": "no tracker reader"})
    if repos and forge_factory is None:
        for repo in repos:
            unreadable.append({"source": f"{repo} branch", "detail": "no forge reader"})

    store_items = None
    if store_fn is not None:
        try:
            store_items = store_fn()
        except Exception as err:
            unreadable.append(_unreadable("board store", err))
            store_items = None
        else:
            if store_items is not None and not isinstance(store_items, list):
                unreadable.append(
                    {
                        "source": "board store",
                        "detail": f"reader returned {type(store_items).__name__}",
                    }
                )
                store_items = None
    held = _held_ticket_keys(store_items)

    if repos and (tracker_factory is not None or forge_factory is not None):
        try:
            live = set(live_keys or ()) | held
        except TypeError:
            live = set(held)
        for repo in repos:
            tracker, forge = None, None
            if tracker_factory is not None:
                try:
                    tracker = tracker_factory(repo)
                except Exception as err:
                    unreadable.append(_unreadable(f"{repo} pulls", err))
            if forge_factory is not None:
                try:
                    forge = forge_factory(repo)
                except Exception as err:
                    unreadable.append(_unreadable(f"{repo} branch", err))
            if tracker is not None:
                partial["prs"].extend(
                    _pr_rows_for_repo(repo, tracker, forge, live, now_epoch, unreadable)
                )
            if forge is not None:
                try:
                    green = forge.default_branch_green(repo)
                except Exception as err:
                    unreadable.append(_unreadable(f"{repo} branch", err))
                    continue
                if green is False:
                    _branch_job_rows(repo, forge, partial, unreadable)

    if store_items is not None and repos:
        decisions, unstarted = _store_signal_rows(
            store_items, repos, now_epoch, ready_label=ready_label, hold_label=hold_label
        )
        partial["decisions"] = decisions
        partial["unstarted"] = unstarted

    if events_fn is not None:
        try:
            rows = events_fn()
        except Exception as err:
            unreadable.append(_unreadable("coordinator events", err))
            rows = None
        if rows is None:
            pass
        elif not isinstance(rows, list):
            unreadable.append(
                {
                    "source": "coordinator events",
                    "detail": f"reader returned {type(rows).__name__}",
                }
            )
        else:
            partial["unacked"] = _unacked_rows(rows, now_epoch)

    return partial


def production_scope(root):
    """`(repos, tracker_factory, forge_factory, notices)` for the check.

    Best-effort production readers over the project's own
    repositories (`drive.driven_repos`, the one resolver for what a
    project drives). An unregistered project has no remote scope: no
    repos, no readers, no notices. Anything else unreadable (the
    registry, the repo map, one repo's tracker setup, the forge)
    reads as `unreadable` notices instead of raising, so the check
    wakes instead of sleeping blind.
    """
    from korapy import drive, projects

    project_name = _project_name(root)
    try:
        registered = projects.load_all()
    except Exception as err:
        return (), None, None, [_unreadable("project registry", err)]
    match = next((entry for entry in registered if entry.name == project_name), None)
    if match is None:
        return (), None, None, []
    try:
        repos = sorted(drive.driven_repos(match))
    except Exception as err:
        return (), None, None, [_unreadable(f"project {project_name} repos", err)]
    if not repos:
        return (), None, None, []
    notices = []
    try:
        short_map = _short_map(match)
    except Exception as err:
        notices.append(_unreadable(f"project {project_name} map", err))
        short_map = {}
    entries = {}
    for short, tracker_repo in short_map.items():
        try:
            entries[tracker_repo] = _tracker_setup(match, short)
        except Exception as err:
            notices.append(_unreadable(f"{tracker_repo} setup", err))
    scoped = [repo for repo in repos if repo in entries]
    for repo in repos:
        if repo not in entries:
            notices.append({"source": f"{repo} pulls", "detail": "no tracker setup"})
    try:
        forge = _production_forge()
    except Exception as err:
        notices.append(_unreadable(f"project {project_name} forge", err))
        forge = None

    def tracker_factory(repo, _entries=entries):
        from korapy.tracker import TrackerError

        try:
            entry = _entries[repo]
        except KeyError:
            raise TrackerError(f"no wake tracker setup for {repo}")
        from korapy import trackers

        return trackers.setup_tracker(entry)

    def forge_factory(repo, _forge=forge):
        from korapy.forge import ForgeError

        if _forge is None:
            raise ForgeError("no wake forge available")
        return _forge

    return (
        scoped,
        tracker_factory if scoped else None,
        forge_factory if scoped and forge is not None else None,
        notices,
    )


def _short_map(match):
    """`{short name: tracker repo}` for one registered project."""
    from korapy import syncli

    return syncli.root_short_map(match.root, syncli.git)


def _tracker_setup(match, short):
    """One repo's tracker setup entry, through the shared factory."""
    from korapy import syncli, trackers

    return trackers.setup_entry(match.root, short, git=syncli.git)


def _production_forge():
    """The pass's own forge, shared by every repository read."""
    from korapy import drivehub

    return drivehub.in_pass_forge()


def _digest_due(last_digest_at, now, digest_every_s):
    """Whether the digest cadence landed since the last digest."""
    if last_digest_at is None:
        return False
    return (now - last_digest_at).total_seconds() >= digest_every_s


def run_check(
    root=None,
    *,
    now=None,
    resolved=None,
    snapshot=None,
    remote_fn=None,
    tracker_factory=None,
    forge_factory=None,
    repos=None,
    store_fn=None,
    events_fn=None,
    agent_rows_fn=None,
    extra_unreadable=(),
    launch_fn,
):
    """Read, decide, record: the `--check` body. Returns (code, verdict, launched).

    `resolved` is the settings resolution (defaults to `settings.load`,
    so host config, defaults and the environment apply); `snapshot`
    overrides the local read (canned snapshots in tests) and is
    mutually exclusive with every reader seam: passing both raises
    `ValueError`, so a future caller cannot silently drop the remote
    merge. `remote_fn` feeds the older tracker-backed fields;
    `tracker_factory`/`forge_factory` feed the pull-request and branch
    signals over the project's own repositories (`repos`, discovered
    through `production_scope` when None); `store_fn`, `events_fn` and
    `agent_rows_fn` default to the local board store, event queue and
    agent registry readers. `extra_unreadable` carries setup notices
    into the verdict. `launch_fn` is the run launcher seam, required
    with no default: a later ticket wires the coordinator run through
    it, and passing None records the wake without launching (the quiet
    path never reaches it). Returns 0 on a wake and 1 when there is
    nothing to judge; a bad project or an unreadable setting raises
    (`UsageError`, `SettingsError`), which the CLI maps to exit 4.
    """
    from korapy.coord import project_root

    remote_seams = (
        remote_fn,
        tracker_factory,
        forge_factory,
        store_fn,
        events_fn,
        agent_rows_fn,
        repos,
    )
    if snapshot is not None and (
        any(seam is not None for seam in remote_seams) or extra_unreadable
    ):
        raise ValueError("run_check takes a snapshot or reader seams, not both")
    moment = now if now is not None else _utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    if resolved is None:
        resolved = settings.load()
    try:
        stage_age_s = resolved["drive.stage_age_s"]
        block_age_s = resolved["coord.block_age_s"]
        digest_every_s = resolved["coord.digest_every"]
        agent_quiet_s = resolved["coord.agent_quiet_s"]
        pr_idle_s = resolved["coord.pr_idle_s"]
        decision_wait_s = resolved["coord.decision_wait_s"]
        unstarted_s = resolved["coord.unstarted_s"]
        event_ack_s = resolved["coord.event_ack_s"]
        ready_label = resolved["board.ready"]
        hold_label = resolved["board.hold_label"]
    except KeyError as err:
        raise settings.SettingsError(f"wake settings missing: {err}")

    if root is None:
        root = project_root()
    prior = read_state(root)
    # One registry load for the whole check: the fleet count, the
    # agent rows and the live-ticket keys all read the same entries,
    # so an agent starting or dying mid-check never shows a split
    # view for one window.
    entries = _agent_entries(root)
    if snapshot is None:
        snapshot = read_snapshot(
            root,
            now=moment,
            remote_fn=remote_fn,
            fleet_fn=lambda _root, _now, _entries=entries: _local_fleet(
                _root, _now, entries=_entries
            ),
        )
        notices = list(extra_unreadable or ())
        if repos is None:
            repos, prod_tracker, prod_forge, scope_notes = production_scope(root)
            notices.extend(scope_notes)
            if tracker_factory is None:
                tracker_factory = prod_tracker
            if forge_factory is None:
                forge_factory = prod_forge
        if store_fn is None:
            store_fn = _default_store_items
        if events_fn is None:
            events_fn = lambda: _default_events_rows(root)
        if agent_rows_fn is None:
            agent_rows_fn = lambda _root, _now, _entries=entries: _agent_rows_fn(
                _root, _now, entries=_entries
            )
        extra = read_remote(
            root,
            repos,
            now=moment.timestamp(),
            tracker_factory=tracker_factory,
            forge_factory=forge_factory,
            store_fn=store_fn,
            events_fn=events_fn,
            agent_rows_fn=agent_rows_fn,
            live_keys=_live_ticket_keys(root, entries=entries),
            ready_label=ready_label,
            hold_label=hold_label,
        )
        for key, value in extra.items():
            if key in snapshot:
                snapshot[key] = value
        snapshot["unreadable"] = list(snapshot.get("unreadable") or []) + notices
        last_raw = (prior or {}).get("last_digest_at")
        last = _parse_time(last_raw) if last_raw else None
        if last is None:
            # A first check and an unparsable stamp both start the
            # cadence quiet; the write below refreshes the stamp so a
            # hand-edited or older-version value never suppresses the
            # digest forever.
            snapshot["digest_due"] = False
        else:
            snapshot["digest_due"] = _digest_due(last, moment, digest_every_s)
    verdict = decide(
        snapshot,
        stage_age_s=stage_age_s,
        block_age_s=block_age_s,
        agent_quiet_s=agent_quiet_s,
        pr_idle_s=pr_idle_s,
        decision_wait_s=decision_wait_s,
        unstarted_s=unstarted_s,
        event_ack_s=event_ack_s,
    )

    fired_digest = any(
        trigger.get("kind") == TRIGGER_DIGEST for trigger in verdict.get("triggers", [])
    )
    last_digest_at = (prior or {}).get("last_digest_at")
    if last_digest_at is None or _parse_time(last_digest_at) is None or fired_digest:
        last_digest_at = moment.isoformat()
    _write_state(
        {
            "schema_version": SCHEMA_VERSION,
            "checked_at": moment.isoformat(),
            "verdict": verdict,
            "last_digest_at": last_digest_at,
        },
        root,
    )

    if verdict["state"] != AWAKE:
        return 1, verdict, False
    launched = False
    if launch_fn is not None:
        launch_fn(verdict, root=root)
        launched = True
    return 0, verdict, launched
