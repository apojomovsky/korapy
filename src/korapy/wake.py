"""The coordinator wake: the pure decide and the `--check` reader.

Docs/29, T1. The waker is cheap by construction: one periodic check
reads only local state, the pure `decide` maps that snapshot onto one
verdict (`awake`, `asleep`, `parked-empty`, `parked-human`), and the
CLI verb records the verdict in the wake state file. No GitHub call,
no agent launch and no model call happens on any check path: later
tickets wire the remote-backed snapshot fields (through `remote_fn`)
and the run path (through `launch_fn`), and the quiet-path test fails
on any call through either fake, so the check can never grow one
unnoticed.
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
AWAKE, ASLEEP, PARKED_EMPTY, PARKED_HUMAN = (
    "awake",
    "asleep",
    "parked-empty",
    "parked-human",
)

#: The seven trigger kinds (docs/29, section 2), one per verdict entry.
TRIGGER_EVENTS = "unresolved-events"
TRIGGER_STALE = "stale-stage"
TRIGGER_STUCK = "stuck"
TRIGGER_BLOCK = "block-aged"
TRIGGER_UPGRADE = "upgrade-due"
TRIGGER_DESIGN = "design-waiting"
TRIGGER_DIGEST = "digest-due"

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
    }


def _age_s(row):
    """A row's age in seconds, or 0.0 when it is missing or unparsable.

    An unparsable age never wakes: triggers need positive evidence, so
    garbage reads as young, never as stale.
    """
    try:
        return float(row.get("age_s") or 0)
    except (TypeError, ValueError):
        return 0.0


def _refs(rows):
    """The refs of trigger rows, in snapshot order."""
    return [str(row.get("ref") or "") for row in rows if row.get("ref")]


def decide(snapshot, *, stage_age_s=DEFAULT_STAGE_AGE_S, block_age_s=DEFAULT_BLOCK_AGE_S):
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
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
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


def _local_fleet(root, now=None):
    """Live agents of this project, from the host registry (pure local read).

    Only entries whose ticket names this project count: an entry
    without a ticket is host-level (quiet, lost, ended) and never
    keeps this project's check awake. The project name is the root's
    basename: roots always come from `coord.project_root`
    (`<state>/projects/<name>`). Startable tickets have no local
    reader yet (the pipeline records land with a later ticket), so
    they read 0 here and `decide` still sees the field.
    """
    from korapy import registry

    project = os.path.basename(os.path.normpath(root))
    live = 0
    try:
        entries = registry.load_all()
    except OSError:
        entries = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        ticket = entry.get("ticket") or {}
        if ticket.get("project") != project:
            continue
        if registry.pid_alive(entry.get("pid")):
            live += 1
    return {"live_agents": live, "startable": 0}


def read_snapshot(root=None, *, now=None, events_fn=None, fleet_fn=None, remote_fn=None):
    """The check's snapshot over already-read local facts.

    `events_fn` and `fleet_fn` default to the local readers above;
    `remote_fn` (None in T1) is where later tickets plug the
    tracker-backed fields (`waiting`, `stuck`, `block`, `upgrade`,
    `designs`, `blocked`); it returns a partial snapshot merged over
    the quiet defaults, and the quiet path never calls it through a
    real network reader.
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


def _digest_due(last_digest_at, now, digest_every_s):
    """Whether the digest cadence landed since the last digest."""
    if last_digest_at is None:
        return False
    return (now - last_digest_at).total_seconds() >= digest_every_s


def run_check(root=None, *, now=None, resolved=None, snapshot=None, remote_fn=None, launch_fn):
    """Read, decide, record: the `--check` body. Returns (code, verdict, launched).

    `resolved` is the settings resolution (defaults to `settings.load`,
    so host config, defaults and the environment apply); `snapshot`
    overrides the local read (canned snapshots in tests) and is
    mutually exclusive with `remote_fn`: passing both raises
    `ValueError`, so a future caller cannot silently drop the remote
    merge; `remote_fn` feeds the tracker-backed fields (None in T1);
    `launch_fn` is the run launcher seam, required with no default: a
    later ticket wires the coordinator run through it, and passing None
    records the wake without launching (the quiet path never reaches
    it). Returns 0 on a wake and 1 when there is nothing to judge; a
    bad project or an unreadable setting raises (`UsageError`,
    `SettingsError`), which the CLI maps to exit 4.
    """
    from korapy.coord import project_root

    if snapshot is not None and remote_fn is not None:
        raise ValueError("run_check takes a snapshot or a remote_fn, not both")
    moment = now if now is not None else _utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    if resolved is None:
        resolved = settings.load()
    try:
        stage_age_s = resolved["drive.stage_age_s"]
        block_age_s = resolved["coord.block_age_s"]
        digest_every_s = resolved["coord.digest_every"]
    except KeyError as err:
        raise settings.SettingsError(f"wake settings missing: {err}")

    if root is None:
        root = project_root()
    prior = read_state(root)
    if snapshot is None:
        snapshot = read_snapshot(root, now=moment, remote_fn=remote_fn)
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
    verdict = decide(snapshot, stage_age_s=stage_age_s, block_age_s=block_age_s)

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
