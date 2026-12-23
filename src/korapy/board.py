"""The board store: a local SQLite cache of the tracker, claims as transactions.

Everything that reads tickets reads this store instead of the tracker.
Slice 1 is the store only: no tracker adapter, no network, no ``gh``,
no CLI verb. Later slices add the tracker interface, the sync
(feed, audit, resync) and the mirror pass that drains the outbox.

Confidence: each row is ``confirmed``, ``pending`` (we wrote it and the
tracker has not shown it back yet) or ``dirty`` (a write failed).
Coordination writes go to an outbox the mirror pass pushes later.
Claims are store transactions: one ``BEGIN IMMEDIATE`` decides the race
with zero tracker calls.

Field ownership decides conflicts. People own their fields
(title, body, labels, priority, closing, their own assignments): a
tracker reading always overwrites those. korapy owns the agent fields
(the claim, in-flight status, the agent): a tracker reading never
originates a value for those. It only settles queued writes: a reading
that echoes a queued value marks it ``sent`` and the row turns
``confirmed``; a fresher reading showing a different value drops the
queued write with reason ``overridden`` (a person won); a stale reading
(older than the queued write) settles nothing. A lost store rebuilds its
claims in the full resync path only: ``Store.adopt_claim`` takes the
tracker's agent into an empty row, with an unknown host and a recovery
epoch. The tracker's in-flight status is never recovered: the schema has
no place to store it.

External items are read-only. An item is external when its author is
not in ``operators`` or it comes from a fork, and an item stays
external once set, except that a pull-request reading recomputes
external from its successful fork lookup in both directions. Every
write to an external item is refused.

Exit codes for the callers later: ``ExternalItem`` is 1 (nothing to do),
``Claimed`` is 2 (the race was lost), ``StoreError`` is 4 (configuration
or usage error). ``README`` needs no change: no verb ships here.
"""

import contextlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field, replace

from korapy import boardstatus

from korapy import paths

#: Schema version stamped as ``PRAGMA user_version``. A database with a
#: newer or unknown version fails closed instead of migrating.
SCHEMA_VERSION = 10

#: The store file inside the state dir.
DB_NAME = "board.sqlite"

CONFIRMED = "confirmed"
PENDING = "pending"
DIRTY = "dirty"

QUEUED = "queued"
SENT = "sent"
DROPPED = "dropped"

#: Korapy-owned fields: the only field names ``enqueue`` accepts. A tracker
#: reading never originates a value for these; it only settles queued writes.
AGENT_FIELDS = ("agent", "status")

_BUSY_TIMEOUT_MS = 5000


class StoreError(Exception):
    """The store is unusable: missing item, newer schema, corrupt file (exit 4)."""

    exit_code = 4


class Claimed(Exception):
    """Another agent holds the claim, or the epoch does not match (exit 2)."""

    exit_code = 2


class ExternalItem(Exception):
    """The item is external: every write to it is refused (exit 1)."""

    exit_code = 1


class RenameRefused(Exception):
    """The target repo already holds rows: refusing a merge (exit 4)."""

    exit_code = 4


#: Every table keyed by tracker repo: the rename verb moves all of them.
RENAME_TABLES = (
    "items",
    "claims",
    "outbox",
    "cursors",
    "status_sets",
    "drift",
    "etags",
    "board_schemas",
    "board_add_cooldown",
    "board_missing",
    "pipeline",
)


@dataclass
class Item:
    """One cached tracker item. ``agent``/``status`` are virtual for reads:
    the claims table and the queued outbox rows are their authority. On a
    tracker reading they carry the tracker's reported values instead, the
    same way ``from_fork`` is input-only for the external rule: the upsert
    settles queued writes against them but never originates values."""

    repo: str
    number: int
    kind: str = "issue"
    title: str = ""
    body: str = ""
    state: str = "open"
    author: str = ""
    labels: list = field(default_factory=list)
    priority: str = ""
    assignees: list = field(default_factory=list)
    url: str = ""
    tracker_updated_at: float = 0.0
    fetched_at: float = 0.0
    confidence: str = CONFIRMED
    external: bool = False
    # `None` reads as no board concepts (tested in `test_eligibility`):
    # readers normalize it with an `isinstance` check, never a guess.
    extra: dict | None = field(default_factory=dict)
    agent: str = ""
    status: str = ""
    from_fork: bool = False


@dataclass
class Claim:
    """The decided claim on an item. ``epoch`` is the fencing token:
    strictly higher for each new owner after a release, never reused."""

    repo: str
    number: int
    agent: str
    host: str
    epoch: int
    claimed_at: float


@dataclass
class OutboxRow:
    """One queued coordination write awaiting the mirror pass."""

    id: int
    repo: str
    number: int
    field: str
    value: str
    created_at: float
    attempts: int
    state: str
    reason: str


def is_external(author, operators, from_fork):
    """True when the item is external: its author is not an operator, or
    it comes from a fork. A missing author counts as external. Pure."""
    if from_fork:
        return True
    names = {str(name).lower() for name in operators or ()}
    return not author or str(author).lower() not in names


def is_ticket(item) -> bool:
    """Whether one reading is a ticket row: only issues are tickets. Pure.

    GitHub's issues feed returns pull requests too, and the adapters
    tag them with ``kind="pr"``. The store is the one place that
    decides: ``upsert_item`` stores every kind (pull-request rows feed
    only the board poll snapshot), and ticket reads never return one,
    so every consumer skips pull requests without checking kinds
    itself. A missing kind reads as an issue, the store's default.
    Linked pulls are untouched: they arrive through the forge, never
    as ticket rows.
    """
    return getattr(item, "kind", "issue") == "issue"


def db_path():
    """The store file: inside the state dir. The only path join for it."""
    return os.path.join(paths.state_dir(), DB_NAME)


#: The tracker cursor table, created by a fresh database and by the v1 to v2
#: migration alike: one definition.
_CURSORS_DDL = """
    CREATE TABLE IF NOT EXISTS cursors(
        repo TEXT NOT NULL, name TEXT NOT NULL,
        value TEXT NOT NULL,
        PRIMARY KEY(repo, name))
"""

#: The Status korapy last set per card: the option id written and the
#: derived state behind the write. A card whose live Status differs
#: from the recorded option id was moved by a person. Created by a
#: fresh database and by the v2 to v3 migration alike: one definition.
_STATUS_SETS_DDL = """
    CREATE TABLE IF NOT EXISTS status_sets(
        repo TEXT NOT NULL, number INTEGER NOT NULL,
        option_id TEXT NOT NULL, derived TEXT NOT NULL,
        set_at REAL NOT NULL,
        PRIMARY KEY(repo, number))
"""

#: The board-drift verdicts the board step records: one row per card
#: out of step with its issue, with the time it was first seen that
#: way. The doctor and the dashboard read this table; only the board
#: step writes it, reconciling every poll. Created by a fresh database
#: and by the v3 to v4 migration alike: one definition.
_DRIFT_DDL = """
    CREATE TABLE IF NOT EXISTS drift(
        repo TEXT NOT NULL, number INTEGER NOT NULL,
        since REAL NOT NULL,
        PRIMARY KEY(repo, number))
"""

#: The GitHub ETags behind the transport's conditional reads: one row
#: per repository and request path, holding the validator, the exact
#: request URL the validator was stored from, and the last small body
#: served with it (None when the body was declined for size). The
#: exact URL guards the serve path: a 304 only serves the body when
#: the request repeats the stored URL, so a resync (no `since`) never
#: serves a feed page stored from a `since`-filtered fetch and marks
#: nothing absent. Created by a fresh database and by the v5 to v6
#: migration alike: one definition.
_ETAGS_DDL = """
    CREATE TABLE IF NOT EXISTS etags(
        repo TEXT NOT NULL, path TEXT NOT NULL,
        url TEXT NOT NULL DEFAULT '',
        etag TEXT NOT NULL, body TEXT,
        PRIMARY KEY(repo, path))
"""

#: The cached board schema per tracker repo: the resolved project id
#: and field ids as JSON plus the pass time it was fetched. The board
#: step reuses a fresh entry instead of spending a schema call per
#: repo per pass, refreshing past ``board.schema_max_age_s``. A cache
#: only: the sync helper reads a corrupt entry as a miss, so the next
#: refresh heals it, while the pass itself keeps degrading exactly as
#: it does today. Created by a fresh database and by the v6 to v7
#: migration alike: one definition.
_BOARD_SCHEMAS_DDL = """
    CREATE TABLE IF NOT EXISTS board_schemas(
        repo TEXT NOT NULL PRIMARY KEY,
        fetched_at REAL NOT NULL,
        payload TEXT NOT NULL)
"""

#: The board add cool-down: items the board refused to take, set aside
#: so a stuck item stops consuming the per-pass write budget. One row
#: per refused ``(repo, number)``: the pass time it may be retried, the
#: consecutive refusal count and the last error. The adopt and Status
#: steps read this before spending budget and write it on a persistent
#: refusal; a later success clears the row. Created by a fresh
#: database and by the v7 to v8 migration alike: one definition.
_BOARD_ADD_COOLDOWN_DDL = """
    CREATE TABLE IF NOT EXISTS board_add_cooldown(
        repo TEXT NOT NULL, number INTEGER NOT NULL,
        next_try REAL NOT NULL,
        failures INTEGER NOT NULL DEFAULT 1,
        last_error TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(repo, number))
"""

#: The issues still off the board: open stored rows the last complete
#: board poll did not hold, with the consecutive complete polls they
#: have been missing and the first sighting. The board step maintains
#: this beside the drift verdicts; the pass summary names the oldest
#: number and the doctor warns past the stall bound. Created by a
#: fresh database and by the v7 to v8 migration alike: one definition.
_BOARD_MISSING_DDL = """
    CREATE TABLE IF NOT EXISTS board_missing(
        repo TEXT NOT NULL, number INTEGER NOT NULL,
        passes INTEGER NOT NULL DEFAULT 1,
        since REAL NOT NULL,
        PRIMARY KEY(repo, number))
"""

#: The loop-owned pipeline stage per ticket (docs/22, section 1):
#: `stage` is one of `pipeline.STAGES`, `updated_at` the last stage
#: move in epoch seconds, `fix_rounds` the resumes spent against the
#: current review head, and `stuck_head` the head recorded when the
#: row moved to `stuck` (null elsewhere, cleared on leaving). One
#: row per ticket with a stage; tickets never claimed carry no row
#: (null stage), and claiming sets `working`. A release keeps the
#: row so `fix_rounds` survives a reclaim. Created by a fresh
#: database and by the v9 to v10 migration alike: one definition.
_PIPELINE_DDL = """
    CREATE TABLE IF NOT EXISTS pipeline(
        repo TEXT NOT NULL, number INTEGER NOT NULL,
        stage TEXT NOT NULL,
        updated_at REAL NOT NULL DEFAULT 0,
        fix_rounds INTEGER NOT NULL DEFAULT 0,
        stuck_head TEXT,
        PRIMARY KEY(repo, number))
"""


def _migrate(conn):
    """Create the schema forward from an empty database, in one place."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS items(
            repo TEXT NOT NULL, number INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'issue',
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'open',
            author TEXT NOT NULL DEFAULT '',
            labels TEXT NOT NULL DEFAULT '[]',
            priority TEXT NOT NULL DEFAULT '',
            assignees TEXT NOT NULL DEFAULT '[]',
            url TEXT NOT NULL DEFAULT '',
            tracker_updated_at REAL NOT NULL DEFAULT 0,
            fetched_at REAL NOT NULL DEFAULT 0,
            confidence TEXT NOT NULL DEFAULT 'confirmed',
            external INTEGER NOT NULL DEFAULT 0,
            extra TEXT NOT NULL DEFAULT '{}',
            from_fork INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(repo, number));
        CREATE TABLE IF NOT EXISTS claims(
            repo TEXT NOT NULL, number INTEGER NOT NULL,
            agent TEXT NOT NULL, host TEXT NOT NULL,
            epoch INTEGER NOT NULL, claimed_at REAL NOT NULL,
            PRIMARY KEY(repo, number));
        CREATE TABLE IF NOT EXISTS outbox(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            repo TEXT NOT NULL, number INTEGER NOT NULL,
            field TEXT NOT NULL, value TEXT NOT NULL,
            created_at REAL NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'queued',
            reason TEXT NOT NULL DEFAULT '');
        """
    )
    conn.execute(_CURSORS_DDL)
    conn.execute(_STATUS_SETS_DDL)
    conn.execute(_DRIFT_DDL)
    conn.execute(_ETAGS_DDL)
    conn.execute(_BOARD_SCHEMAS_DDL)
    conn.execute(_BOARD_ADD_COOLDOWN_DDL)
    conn.execute(_BOARD_MISSING_DDL)
    conn.execute(_PIPELINE_DDL)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def _migrate_1_to_2(conn):
    """Forward a version-1 database: add the tracker cursor table."""
    conn.execute(_CURSORS_DDL)
    conn.execute("PRAGMA user_version=2")


def _migrate_2_to_3(conn):
    """Forward a version-2 database: add the last-set Status table."""
    conn.execute(_STATUS_SETS_DDL)
    conn.execute("PRAGMA user_version=3")


def _migrate_3_to_4(conn):
    """Forward a version-3 database: add the board-drift verdicts table."""
    conn.execute(_DRIFT_DDL)
    conn.execute("PRAGMA user_version=4")


def _migrate_4_to_5(conn):
    """Forward a version-4 database: persist the pull-request fork flag.

    A fork origin never changes, so the stored flag stays authoritative
    once written: later passes prime the tracker's fork cache from it
    instead of spending a ``pulls/{n}`` read per pull request.
    """
    conn.execute("ALTER TABLE items ADD COLUMN from_fork INTEGER NOT NULL DEFAULT 0")
    conn.execute("PRAGMA user_version=5")


def _migrate_5_to_6(conn):
    """Forward a version-5 database: add the GitHub ETags table."""
    conn.execute(_ETAGS_DDL)
    conn.execute("PRAGMA user_version=6")


def _migrate_6_to_7(conn):
    """Forward a version-6 database: add the board schema cache table."""
    conn.execute(_BOARD_SCHEMAS_DDL)
    conn.execute("PRAGMA user_version=7")


def _migrate_7_to_8(conn):
    """Forward a version-7 database: add the add cool-down and missing tables."""
    conn.execute(_BOARD_ADD_COOLDOWN_DDL)
    conn.execute(_BOARD_MISSING_DDL)
    conn.execute("PRAGMA user_version=8")


def _migrate_8_to_9(conn):
    """Forward a version-8 database: add the loop-owned pipeline table."""
    conn.execute(_PIPELINE_DDL)
    conn.execute("PRAGMA user_version=9")


def _migrate_9_to_10(conn):
    """Forward a version-9 database: record the head a stuck row stopped at."""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(pipeline)").fetchall()]
    if "stuck_head" not in columns:
        conn.execute("ALTER TABLE pipeline ADD COLUMN stuck_head TEXT")
    conn.execute("PRAGMA user_version=10")


#: SQLite primary error codes where a failed ``VACUUM INTO`` means the
#: target name is already taken: 1 is what this tree reports for
#: ``output file already exists``, 14 covers builds that report the
#: same refusal as a failed open. Either keeps the winner's backup.
_VACUUM_TARGET_TAKEN_CODES = frozenset({1, 14})


def _vacuum_message_taken(err):
    """Whether ``err`` says the ``VACUUM INTO`` target name is taken."""
    return "already exists" in str(err).lower()


def _vacuum_target_taken(err):
    """Whether ``err`` lost a backup-name race against a concurrent opener.

    The English message and the stable error code are read together:
    either one keeps the winner's backup, so a reworded message still
    lands on the code. The attribute is missing on hand-built errors,
    so it is read leniently.
    """
    if _vacuum_message_taken(err):
        return True
    return getattr(err, "sqlite_errorcode", None) in _VACUUM_TARGET_TAKEN_CODES


def _backup_candidate_is_database(path):
    """Whether ``path`` opens as a SQLite database, read-only.

    A code-only conflict match is weak: the generic code also covers
    genuine mid-copy failures that leave a partial file. The kept
    target must prove it is the winner's database before it stays.
    """
    try:
        conn = sqlite3.connect(
            paths.sqlite_read_only_uri(path), uri=True, timeout=_BUSY_TIMEOUT_MS / 1000
        )
    except sqlite3.Error:
        return False
    with contextlib.closing(conn):
        try:
            conn.execute("PRAGMA user_version").fetchone()
        except sqlite3.Error:
            return False
    return True


@contextlib.contextmanager
def _txn(conn):
    """One atomic store transaction; rolls back instead of half-writing."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def _canon(value):
    """Comparable text for one outbox value or tracker reading."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, dict)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _reading_value(item, field):
    """The tracker's value for ``field`` from one reading: an attribute,
    else a project board field from ``extra``."""
    value = getattr(item, field, None)
    if value is None and isinstance(item.extra, dict):
        value = item.extra.get(field)
    return _canon(value)


#: The milestone concepts in a reading's ``extra``: one milestone, so
#: one fact in three keys. The due date and the closed flag describe
#: the titled milestone, never the ticket on their own.
_MILESTONE_KEYS = ("milestone", "milestone_due", "milestone_closed")


def _cleared(value):
    """Whether one carried value is the cleared encoding. Pure."""
    return value is None or (isinstance(value, list) and not value)


def merge_extra(stored, reading):
    """The stored board concepts plus one reading's carried keys.

    A reading overwrites only the concepts it carries: an absent key
    keeps the stored value, while the cleared encoding removes the key
    whatever the stored type (None or an empty list both clear, whether
    the stored value is a scalar or a list). One exception: the
    milestone keys are one fact, so a merged row with no title (or a
    blank one) keeps no due date or closed flag, whatever the reading
    carried or omitted, and a reading that names a different milestone
    drops a stored due date or flag it does not carry, because those
    keys describe the titled milestone and a ticket that loses or
    changes its milestone must not keep the old one's facts.
    A reading that is not a dict carries nothing. Pure."""
    merged = dict(stored)
    if not isinstance(reading, dict):
        return merged
    for key, value in reading.items():
        if _cleared(value):
            merged.pop(key, None)
        else:
            merged[key] = value
    title = merged.get("milestone")
    if _cleared(title) or (isinstance(title, str) and not title.strip()):
        for key in _MILESTONE_KEYS:
            merged.pop(key, None)
    elif "milestone" in reading and title != stored.get("milestone"):
        for key in _MILESTONE_KEYS[1:]:
            if key not in reading:
                merged.pop(key, None)
    return merged


class Store:
    """One open board store. One connection per thread; methods commit
    per call, and claim/release decide inside a single transaction."""

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    # -- reads ---------------------------------------------------------

    def _row(self, repo, number):
        return self._conn.execute(
            "SELECT repo, number, kind, title, body, state, author, labels,"
            " priority, assignees, url, tracker_updated_at, fetched_at,"
            " confidence, external, extra, from_fork"
            " FROM items WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()

    def _item_from_row(self, row):
        """One cached item from a raw items row, without coordination state.

        Shared by the ticket readers (which overlay claims and queued
        writes on top) and the poll snapshot (which needs every kind,
        including pull requests, exactly as stored).
        """
        try:
            labels = json.loads(row[7])
            assignees = json.loads(row[9])
            extra = json.loads(row[15])
        except ValueError as err:
            raise StoreError(f"unusable item {row[0]}#{row[1]}: corrupt JSON: {err}")
        if not isinstance(labels, list) or not isinstance(assignees, list):
            raise StoreError(f"unusable item {row[0]}#{row[1]}: labels and assignees must be lists")
        if not isinstance(extra, dict):
            raise StoreError(f"unusable item {row[0]}#{row[1]}: extra must be an object")
        return Item(
            repo=row[0],
            number=row[1],
            kind=row[2],
            title=row[3],
            body=row[4],
            state=row[5],
            author=row[6],
            labels=labels,
            priority=row[8],
            assignees=assignees,
            url=row[10],
            tracker_updated_at=row[11],
            fetched_at=row[12],
            confidence=row[13],
            external=bool(row[14]),
            extra=extra,
            from_fork=bool(row[16]),
        )

    def _holder(self, repo, number):
        row = self._conn.execute(
            "SELECT agent, host, epoch, claimed_at FROM claims WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        if row is None or not row[0]:
            return None
        return Claim(repo, number, row[0], row[1], row[2], row[3])

    def _queued_value(self, repo, number, field):
        row = self._conn.execute(
            "SELECT value FROM outbox WHERE repo=? AND number=? AND field=?"
            " AND state=? ORDER BY id ASC LIMIT 1",
            (repo, number, field, QUEUED),
        ).fetchone()
        return row[0] if row else None

    def _queued(self, repo, number):
        return self._conn.execute(
            "SELECT id, repo, number, field, value, created_at, attempts,"
            " state, reason FROM outbox WHERE repo=? AND number=?"
            " AND state=? ORDER BY id ASC",
            (repo, number, QUEUED),
        ).fetchall()

    def _get(self, repo, number):
        """The stored item with read-your-writes overlays, or None.

        A row for a pull request reads as missing: the store keeps
        them for the board poll snapshot only, and every ticket reader
        skips them.
        """
        row = self._row(repo, number)
        if row is None or row[2] != "issue":
            return None
        holder = self._holder(repo, number)
        queued_agent = self._queued_value(repo, number, "agent")
        queued_status = self._queued_value(repo, number, "status")
        found = self._item_from_row(row)
        return replace(
            found,
            agent=holder.agent if holder else (queued_agent or ""),
            status=queued_status or "",
        )

    def item(self, repo, number, *, now, max_age=None):
        """The cached item and whether it is fresh. Fresh is false for a
        missing item, and when ``max_age`` is given and the row is older
        than it. A pull-request row reads as missing."""
        found = self._get(repo, number)
        if found is None:
            return None, False
        if max_age is not None and now - found.fetched_at > max_age:
            return found, False
        return found, True

    def items(self, repo=None, state=None, label=None):
        """Cached items, oldest first, filtered by repo, state and label.

        Pull-request rows are never returned: only issue rows are tickets.
        One bulk read, not one query per row: the item rows, the claims
        and the queued overlays each arrive in a single statement, so a
        2,000-ticket board lists in a fixed few statements."""
        query = (
            "SELECT repo, number, kind, title, body, state, author, labels,"
            " priority, assignees, url, tracker_updated_at, fetched_at,"
            " confidence, external, extra, from_fork"
            " FROM items ORDER BY fetched_at ASC, repo ASC, number ASC"
        )
        args: list = []
        clauses = []
        if repo is not None:
            clauses.append("repo=?")
            args.append(repo)
        if state is not None:
            clauses.append("state=?")
            args.append(state)
        if clauses:
            query = (
                "SELECT repo, number, kind, title, body, state, author, labels,"
                " priority, assignees, url, tracker_updated_at, fetched_at,"
                " confidence, external, extra, from_fork FROM items WHERE "
                + " AND ".join(clauses)
                + " ORDER BY fetched_at ASC, repo ASC, number ASC"
            )
        holders = self.claims_all()
        queued: dict = {}
        for row_repo, row_number, field, value in self._conn.execute(
            "SELECT repo, number, field, value FROM outbox"
            " WHERE state=? AND field IN ('agent', 'status') ORDER BY id ASC",
            (QUEUED,),
        ).fetchall():
            queued.setdefault((row_repo, row_number, field), value)
        out = []
        for row in self._conn.execute(query, args).fetchall():
            if row[2] != "issue":
                continue
            found = self._item_from_row(row)
            holder = holders.get((found.repo, found.number))
            agent = (
                holder.agent if holder else (queued.get((found.repo, found.number, "agent")) or "")
            )
            status = queued.get((found.repo, found.number, "status")) or ""
            found = replace(found, agent=agent, status=status)
            if label is not None and label not in (found.labels or []):
                continue
            out.append(found)
        return out

    def repos(self):
        """Tracker repos holding cached rows, sorted, without parsing any row.

        Raw repo names only: ``items`` parses every row's JSON, so one
        corrupt row breaks the whole listing, while this query never
        touches row JSON and a corrupt row cannot hide the healthy
        repos. Only repos holding issue rows are listed: pull-request
        rows feed the board poll snapshot, never the feed sync, so a
        repo with nothing but pull requests is not fanned out. The
        filter reads the plain ``kind`` column, so the listing still
        parses no row JSON. The only resolver for the repo list the
        sync step fans out over.
        """
        rows = self._conn.execute(
            "SELECT DISTINCT repo FROM items WHERE kind='issue' ORDER BY repo"
        ).fetchall()
        return [row[0] for row in rows]

    def poll_snapshot(self):
        """Every cached row as an ``Item``, issues and pull requests alike.

        One bulk read, no per-row follow-ups and no coordination state:
        the board poll reuses a row's issue facts when they already cover
        the node's own issue time, so an unchanged card costs no per-item
        REST call whatever repository it lives in. Ticket readers still
        hide pull-request rows (see ``item`` and ``items``); only the
        poll snapshot and the fork seeding read them. A corrupt row
        raises ``StoreError`` naming the item, so the sync step falls
        back to live reads exactly as it does for a corrupt ticket row.
        """
        rows = self._conn.execute(
            "SELECT repo, number, kind, title, body, state, author, labels,"
            " priority, assignees, url, tracker_updated_at, fetched_at,"
            " confidence, external, extra, from_fork"
            " FROM items ORDER BY repo ASC, number ASC"
        ).fetchall()
        return [self._item_from_row(row) for row in rows]

    def claim_of(self, repo, number):
        """The decided claim holding (``repo``, ``number``), or None.

        Read-only: the agent, host, epoch and claimed time straight from
        the claim row, so a pass can release with the stored epoch.
        """
        return self._holder(repo, number)

    def claims_all(self):
        """Every decided claim, keyed by (``repo``, ``number``).

        One statement for the whole table: the bulk readers (`items`,
        the tickets section, the needs-you join) never pay one query
        per ticket. Rows with an empty agent read as no claim, exactly
        like `claim_of`.
        """
        found = {}
        for agent, host, epoch, claimed_at, repo, number in self._conn.execute(
            "SELECT agent, host, epoch, claimed_at, repo, number FROM claims"
        ).fetchall():
            if not agent:
                continue
            found[(repo, number)] = Claim(repo, number, agent, host, epoch, claimed_at)
        return found

    def pipeline_get(self, repo, number):
        """The loop-owned pipeline row for (``repo``, ``number``), or None.

        ``{"stage", "updated_at", "fix_rounds", "stuck_head"}`` when
        the ticket carries a stage, else None for unclaimed tickets
        with no row. A stored stage outside ``pipeline.STAGES``
        raises ``StoreError`` naming the item, so a corrupt stage
        stays visible instead of silently absorbed.
        """
        from korapy import pipeline

        row = self._conn.execute(
            "SELECT stage, updated_at, fix_rounds, stuck_head"
            " FROM pipeline WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        if row is None:
            return None
        stage, updated_at, fix_rounds, stuck_head = row[0], row[1], row[2], row[3]
        if stage not in pipeline.STAGES:
            raise StoreError(f"unusable pipeline stage for {repo}#{number}: {stage!r}")
        try:
            moment = float(updated_at)
        except (TypeError, ValueError):
            raise StoreError(f"unusable pipeline updated_at for {repo}#{number}: {updated_at!r}")
        if isinstance(fix_rounds, bool) or not isinstance(fix_rounds, int) or fix_rounds < 0:
            raise StoreError(f"unusable pipeline fix_rounds for {repo}#{number}: {fix_rounds!r}")
        if stuck_head is not None and not isinstance(stuck_head, str):
            raise StoreError(f"unusable pipeline stuck_head for {repo}#{number}: {stuck_head!r}")
        return {
            "stage": stage,
            "updated_at": moment,
            "fix_rounds": fix_rounds,
            "stuck_head": stuck_head,
        }

    def pipeline_set(self, repo, number, stage, *, now, fix_rounds=0, stuck_head=None):
        """Record the loop-owned pipeline stage for (``repo``, ``number``).

        One upsert: the stage must name ``pipeline.STAGES`` and
        ``fix_rounds`` an integer of zero or more, else ``StoreError``.
        ``stuck_head`` is the head recorded when the row moves to
        `stuck` (nothing elsewhere: leaving `stuck` clears it by
        passing nothing). Later passes advance the stage through
        ``pipeline.advance``; this is the one writer they call.
        """
        from korapy import pipeline

        if stage not in pipeline.STAGES:
            raise StoreError(f"unknown pipeline stage {stage!r} for {repo}#{number}")
        if isinstance(fix_rounds, bool) or not isinstance(fix_rounds, int) or fix_rounds < 0:
            raise StoreError(f"unusable pipeline fix_rounds for {repo}#{number}: {fix_rounds!r}")
        if stuck_head is not None and not isinstance(stuck_head, str):
            raise StoreError(f"unusable pipeline stuck_head for {repo}#{number}: {stuck_head!r}")
        try:
            moment = float(now)
        except (TypeError, ValueError):
            raise StoreError(f"unusable pipeline updated_at for {repo}#{number}: {now!r}")
        self._conn.execute(
            "INSERT INTO pipeline(repo, number, stage, updated_at, fix_rounds, stuck_head)"
            " VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(repo, number) DO UPDATE SET stage=excluded.stage,"
            " updated_at=excluded.updated_at, fix_rounds=excluded.fix_rounds,"
            " stuck_head=excluded.stuck_head",
            (repo, number, stage, moment, fix_rounds, stuck_head),
        )

    def pipeline_stuck_rows(self):
        """Every pipeline row in `stuck`, as [(repo, number)].

        One statement for the whole table, ordered for deterministic
        passes, so the stuck-release sweep never pays one query per
        ticket. A corrupt `stuck_head` on a stuck row raises
        `StoreError` naming the item, like `pipeline_get`, so a bad
        head stays visible instead of releasing the wrong row.
        """
        found = []
        for repo, number, stuck_head in self._conn.execute(
            "SELECT repo, number, stuck_head FROM pipeline"
            " WHERE stage='stuck' ORDER BY repo, number"
        ).fetchall():
            if stuck_head is not None and not isinstance(stuck_head, str):
                raise StoreError(
                    f"unusable pipeline stuck_head for {repo}#{number}: {stuck_head!r}"
                )
            found.append((repo, number))
        return found

    def _pipeline_ensure_working(self, repo, number, *, now):
        """Carry the claim invariant: claiming sets `working`.

        A ticket with no pipeline row starts at `working` with zero
        fix rounds; a ticket that already carries a stage moves to
        `working` with its fix-round count kept, so the later
        reset-then-increment owns the counter alone. Goes through
        `pipeline_set`, the one writer, so `now` is validated to
        `StoreError` and later column changes land in one place.
        """
        row = self.pipeline_get(repo, number)
        if row is None:
            self.pipeline_set(repo, number, "working", now=now)
            return
        self.pipeline_set(repo, number, "working", now=now, fix_rounds=row["fix_rounds"])

    def titles(self):
        """Every issue title, keyed by (``repo``, ``number``).

        One light statement with no row JSON: the snapshot title join
        never parses the labels, assignees and extra of every row twice.
        """
        return {
            (repo, number): title
            for repo, number, title in self._conn.execute(
                "SELECT repo, number, title FROM items WHERE kind='issue'"
            ).fetchall()
        }

    def get_cursor(self, repo, name):
        """The stored tracker cursor for ``repo`` and ``name``, or None."""
        row = self._conn.execute(
            "SELECT value FROM cursors WHERE repo=? AND name=?", (repo, name)
        ).fetchone()
        return row[0] if row else None

    def set_cursor(self, repo, name, value):
        """Store the tracker cursor for ``repo`` and ``name``."""
        self._conn.execute(
            "INSERT INTO cursors(repo, name, value) VALUES(?, ?, ?)"
            " ON CONFLICT(repo, name) DO UPDATE SET value=excluded.value",
            (repo, name, value),
        )

    def clear_cursor(self, repo, name):
        """Drop the stored cursor for ``repo`` and ``name``, if any."""
        self._conn.execute("DELETE FROM cursors WHERE repo=? AND name=?", (repo, name))

    def board_schema_get(self, repo):
        """The cached board schema payload and its fetch time for ``repo``.

        ``(payload, fetched_at)`` where payload is the stored dict, or
        None when the repo cached nothing. A corrupt entry raises
        ``StoreError`` naming the repo, so the sync helper reads it as
        a miss and the next refresh heals it.
        """
        row = self._conn.execute(
            "SELECT fetched_at, payload FROM board_schemas WHERE repo=?", (repo,)
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row[1])
        except ValueError as err:
            raise StoreError(f"unusable board schema for {repo}: corrupt JSON: {err}")
        if not isinstance(payload, dict):
            raise StoreError(f"unusable board schema for {repo}: payload must be an object")
        return payload, row[0]

    def board_schema_put(self, repo, payload, fetched_at):
        """Remember the board schema ``payload`` for ``repo`` at ``fetched_at``.

        Overwrites any earlier entry: only the latest fetch proves the
        next pass fresh. A cache write only, so the board step keeps
        its own degradation when the store itself is unreachable.
        """
        self._conn.execute(
            "INSERT INTO board_schemas(repo, fetched_at, payload) VALUES(?, ?, ?)"
            " ON CONFLICT(repo) DO UPDATE SET"
            " fetched_at=excluded.fetched_at, payload=excluded.payload",
            (repo, fetched_at, json.dumps(payload, sort_keys=True)),
        )

    def get_etag(self, repo, path):
        """``(etag, body, url)`` behind the transport's conditional read.

        ``(None, None, "")`` when unknown. `url` is the exact request
        URL the validator was stored from: the transport serves the
        body on a 304 only when the request repeats it.
        """
        row = self._conn.execute(
            "SELECT etag, body, url FROM etags WHERE repo=? AND path=?", (repo, path)
        ).fetchone()
        if row is None:
            return None, None, ""
        return row[0], row[1], row[2] or ""

    def set_etag(self, repo, path, etag, body, url):
        """Remember ``(etag, body, url)`` for ``(repo, path)`` (`body` may be None).

        Overwrites any earlier row: only the latest validator proves
        the next read unchanged. An empty validator is refused: it
        could never revalidate.
        """
        if not isinstance(etag, str) or not etag:
            raise ValueError(f"refusing to store an empty etag for {repo} {path}")
        self._conn.execute(
            "INSERT INTO etags(repo, path, etag, body, url) VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(repo, path) DO UPDATE SET"
            " etag=excluded.etag, body=excluded.body, url=excluded.url",
            (repo, path, etag, body, url),
        )

    def status_set_of(self, repo, number):
        """The Status korapy last set on (``repo``, ``number``), or None.

        Read-only: the recorded option id and derived state, so the
        pass can tell a person's manual move from its own last write.
        """
        row = self._conn.execute(
            "SELECT option_id, derived FROM status_sets WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        if row is None:
            return None
        return boardstatus.StatusRecord(option_id=row[0], derived=row[1])

    def record_status_set(self, repo, number, option_id, derived, *, now):
        """Remember the Status just set on (``repo``, ``number``).

        Overwrites any earlier record for the card: only the latest
        write decides whether the live value is still korapy's.
        """
        self._conn.execute(
            "INSERT INTO status_sets(repo, number, option_id, derived, set_at)"
            " VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(repo, number) DO UPDATE SET"
            " option_id=excluded.option_id, derived=excluded.derived,"
            " set_at=excluded.set_at",
            (repo, number, option_id, derived, now),
        )

    def note_drift(self, repo, number, *, now):
        """Flag (``repo``, ``number``) as out of step with its issue.

        The first sighting wins: a card that stays drifted keeps its
        original ``since``, so the doctor's age counts the whole drift,
        not the last poll. Only the board step calls this, reconciling
        every poll; the doctor and the dashboard only read.
        """
        self._conn.execute(
            "INSERT INTO drift(repo, number, since) VALUES(?, ?, ?)"
            " ON CONFLICT(repo, number) DO NOTHING",
            (repo, number, now),
        )

    def clear_drift(self, repo, number):
        """Clear the drift flag on (``repo``, ``number``), if any."""
        self._conn.execute("DELETE FROM drift WHERE repo=? AND number=?", (repo, number))

    def drift_flags(self):
        """Every drift verdict as ``(repo, number, since)``, ordered by repo and number.

        Read-only: the doctor counts one repo's rows against its age
        setting, and the dashboard sums the whole table.
        """
        return [
            (row[0], row[1], row[2])
            for row in self._conn.execute(
                "SELECT repo, number, since FROM drift ORDER BY repo ASC, number ASC"
            ).fetchall()
        ]

    def note_add_skip(self, repo, number, *, now, cooldown_s, error):
        """Set aside a board write the board refused: retry past ``now`` + ``cooldown_s``.

        The first sighting counts once against the pass budget and every
        later sighting while cooling costs nothing: the adopt and Status
        steps skip a cooling row without attempting or counting it, so a
        stuck item stops eating the per-pass budget. A later success
        clears the row with ``clear_add_skip``.
        """
        self._conn.execute(
            "INSERT INTO board_add_cooldown(repo, number, next_try, failures, last_error)"
            " VALUES(?, ?, ?, 1, ?)"
            " ON CONFLICT(repo, number) DO UPDATE SET"
            " next_try=excluded.next_try, failures=failures+1,"
            " last_error=excluded.last_error",
            (repo, number, now + cooldown_s, str(error or "")),
        )

    def add_skip_cooling(self, repo, number, *, now) -> bool:
        """Whether (``repo``, ``number``) is still set aside: retry only past ``next_try``."""
        row = self._conn.execute(
            "SELECT next_try FROM board_add_cooldown WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        return row is not None and now < row[0]

    def add_cooling_for(self, repo, *, now):
        """The ``(repo, number)`` pairs of ``repo`` still set aside at ``now``."""
        return [
            (row[0], row[1])
            for row in self._conn.execute(
                "SELECT repo, number FROM board_add_cooldown"
                " WHERE repo=? AND next_try>? ORDER BY number ASC",
                (repo, now),
            ).fetchall()
        ]

    def write_errors(self, repo):
        """The set-aside board writes of ``repo`` as ``(number, failures, last error)``.

        Read-only: every recorded write failure the board has not taken
        yet, oldest number first, so the doctor names the failing cards
        with the first error. A cleared write reads as nothing, the way
        the cooling check reads it.
        """
        return [
            (row[0], row[1], row[2])
            for row in self._conn.execute(
                "SELECT number, failures, last_error FROM board_add_cooldown"
                " WHERE repo=? ORDER BY number ASC",
                (repo,),
            ).fetchall()
        ]

    def clear_add_skip(self, repo, number):
        """Forget the set-aside for (``repo``, ``number``): the board took it."""
        self._conn.execute(
            "DELETE FROM board_add_cooldown WHERE repo=? AND number=?", (repo, number)
        )

    def note_missing(self, repo, number, *, now):
        """Count one more complete poll with (``repo``, ``number``) off the board.

        The first sighting keeps its ``since``; later sightings only
        raise the pass count, so the pass summary and the doctor read
        the whole stall, not the last poll.
        """
        self._conn.execute(
            "INSERT INTO board_missing(repo, number, passes, since)"
            " VALUES(?, ?, 1, ?)"
            " ON CONFLICT(repo, number) DO UPDATE SET passes=passes+1",
            (repo, number, now),
        )

    def clear_missing(self, repo, number):
        """Forget (``repo``, ``number``): it is on the board, closed or gone."""
        self._conn.execute("DELETE FROM board_missing WHERE repo=? AND number=?", (repo, number))

    def missing_for(self, repo=None):
        """Off-board rows as ``(repo, number, passes, since)``, oldest number first.

        Read-only: the pass summary names the oldest number and the
        doctor warns past the stall bound. With ``repo`` only that
        repository's rows are returned.
        """
        query = "SELECT repo, number, passes, since FROM board_missing"
        args: list = []
        if repo is not None:
            query += " WHERE repo=?"
            args.append(repo)
        query += " ORDER BY number ASC, repo ASC"
        return [
            (row[0], row[1], row[2], row[3]) for row in self._conn.execute(query, args).fetchall()
        ]

    def queued_writes(self, limit=None):
        """Queued outbox rows, oldest first, at most ``limit``."""
        query = (
            "SELECT id, repo, number, field, value, created_at, attempts,"
            " state, reason FROM outbox WHERE state=? ORDER BY id ASC"
        )
        args: list = [QUEUED]
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        return [OutboxRow(*row) for row in self._conn.execute(query, args).fetchall()]

    def rename_counts(self, repo):
        """Row counts per keyed table for ``repo``. Pure reads, no writes."""
        return {
            table: self._conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE repo=?", (repo,)
            ).fetchone()[0]
            for table in RENAME_TABLES
        }

    def outbox_rows(self, state=None):
        """Outbox rows for inspection, oldest first, optionally by state."""
        query = (
            "SELECT id, repo, number, field, value, created_at, attempts, state, reason FROM outbox"
        )
        args: list = []
        if state is not None:
            query += " WHERE state=?"
            args.append(state)
        query += " ORDER BY id ASC"
        return [OutboxRow(*row) for row in self._conn.execute(query, args).fetchall()]

    # -- writes --------------------------------------------------------

    def _set_confidence(self, repo, number):
        """Pending while a write is queued, dirty while a write failed,
        confirmed once the queue drains."""
        remaining = self._queued(repo, number)
        current = self._conn.execute(
            "SELECT confidence FROM items WHERE repo=? AND number=?",
            (repo, number),
        ).fetchone()
        if not remaining:
            confidence = CONFIRMED
        elif current and current[0] == DIRTY:
            confidence = DIRTY
        else:
            confidence = PENDING
        self._conn.execute(
            "UPDATE items SET confidence=? WHERE repo=? AND number=?",
            (confidence, repo, number),
        )

    def upsert_item(self, item, *, operators, now):
        """Apply a tracker reading. People-owned fields always take the
        tracker's value, while board concepts in ``extra`` merge by key:
        a reading overwrites only the concepts it carries, and only the
        cleared encoding (None or an empty list, whatever the stored
        type) removes one. A stored row whose ``extra`` is corrupt or
        not an object raises ``StoreError`` naming the item instead of
        healing by overwrite, so the damage stays visible. Korapy-owned
        fields are never originated here:
        the reading only settles queued writes. A fresh tracker value
        echoing a queued write marks it sent, a fresh different value
        drops it as overridden, and a reading that says nothing (an empty
        value, e.g. a title-only edit that left no label behind) settles
        nothing. A stale reading settles nothing either and keeps the
        stored concepts. A reading for a pull request is stored like any
        other: only the board poll snapshot and the fork seeding read it
        (ticket readers hide it), and its fork flag rides along because
        a fork origin never changes. Its external bit is recomputed from
        the reading instead of staying sticky: the reading carries a
        successful fork lookup, so a healed flag clears and a new fork
        sets. The claim and the queued writes are
        still dropped for a pull request: coordination state is never kept
        for one, so the mirror pass cannot write to it."""
        with _txn(self._conn):
            if not is_ticket(item):
                self._conn.execute(
                    "DELETE FROM claims WHERE repo=? AND number=?",
                    (item.repo, item.number),
                )
                self._conn.execute(
                    "DELETE FROM pipeline WHERE repo=? AND number=?",
                    (item.repo, item.number),
                )
                self._conn.execute(
                    "UPDATE outbox SET state=?, reason=? WHERE repo=? AND number=? AND state=?",
                    (DROPPED, "not-a-ticket", item.repo, item.number, QUEUED),
                )
            stored = self._row(item.repo, item.number)
            if item.kind == "pr":
                # A pull-request reading carries a successful fork lookup
                # (a failed one raises before the upsert), so it
                # recomputes external in both directions: a later
                # successful read heals a guessed flag, and a failed
                # read never reaches this line to change the stored
                # value.
                external = is_external(item.author, operators, item.from_fork)
            else:
                external = bool(
                    (stored and stored[14]) or is_external(item.author, operators, item.from_fork)
                )
            try:
                labels = json.dumps(list(item.labels or []))
                assignees = json.dumps(list(item.assignees or []))
            except (TypeError, ValueError) as err:
                raise StoreError(f"unusable item {item.repo}#{item.number}: {err}")
            try:
                base = json.loads(stored[15]) if stored is not None else {}
            except ValueError as err:
                raise StoreError(f"unusable item {item.repo}#{item.number}: corrupt extra: {err}")
            if not isinstance(base, dict):
                raise StoreError(
                    f"unusable item {item.repo}#{item.number}: extra must be an object"
                )
            try:
                extra = json.dumps(merge_extra(base, item.extra))
            except (TypeError, ValueError) as err:
                raise StoreError(f"unusable item {item.repo}#{item.number}: {err}")
            if stored is None:
                self._conn.execute(
                    "INSERT INTO items(repo, number, kind, title, body, state,"
                    " author, labels, priority, assignees, url,"
                    " tracker_updated_at, fetched_at, confidence, external, extra,"
                    " from_fork)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.repo,
                        item.number,
                        item.kind,
                        item.title,
                        item.body,
                        item.state,
                        item.author,
                        labels,
                        item.priority,
                        assignees,
                        item.url,
                        item.tracker_updated_at,
                        now,
                        CONFIRMED,
                        int(external),
                        extra,
                        int(bool(item.from_fork)),
                    ),
                )
            else:
                if item.tracker_updated_at >= stored[11]:
                    self._conn.execute(
                        "UPDATE items SET kind=?, title=?, body=?, state=?,"
                        " author=?, labels=?, priority=?, assignees=?, url=?,"
                        " tracker_updated_at=?, fetched_at=?, external=?, extra=?,"
                        " from_fork=?"
                        " WHERE repo=? AND number=?",
                        (
                            item.kind,
                            item.title,
                            item.body,
                            item.state,
                            item.author,
                            labels,
                            item.priority,
                            assignees,
                            item.url,
                            item.tracker_updated_at,
                            now,
                            int(external),
                            extra,
                            int(bool(item.from_fork)),
                            item.repo,
                            item.number,
                        ),
                    )
                else:
                    self._conn.execute(
                        "UPDATE items SET fetched_at=?, external=?, from_fork=?"
                        " WHERE repo=? AND number=?",
                        (
                            now,
                            int(external),
                            int(bool(item.from_fork)),
                            item.repo,
                            item.number,
                        ),
                    )
            for row in self._queued(item.repo, item.number):
                _id, _, _, queued_field, queued_value, created_at, _, _, _ = row
                if item.tracker_updated_at <= created_at:
                    continue
                seen = _reading_value(item, queued_field)
                if seen == queued_value:
                    self._conn.execute("UPDATE outbox SET state=? WHERE id=?", (SENT, _id))
                elif seen == "":
                    continue
                else:
                    self._conn.execute(
                        "UPDATE outbox SET state=?, reason=? WHERE id=?",
                        (DROPPED, "overridden", _id),
                    )
            self._set_confidence(item.repo, item.number)

    def mark_absent(self, repo, number, *, now):
        """Flag a store row the tracker's full listing no longer holds.

        The row stays: the item was deleted or transferred, and only the
        tracker knows which. Confidence turns dirty with no outbox reason
        behind it; ``fetched_at`` moves to now, since absence was just
        verified. Unknown rows are a caller bug."""
        with _txn(self._conn):
            row = self._row(repo, number)
            if row is None or row[2] != "issue":
                raise StoreError(f"unknown item {repo}#{number}")
            self._conn.execute(
                "UPDATE items SET confidence=?, fetched_at=? WHERE repo=? AND number=?",
                (DIRTY, now, repo, number),
            )

    def _require_writable(self, repo, number):
        row = self._row(repo, number)
        if row is None or row[2] != "issue":
            raise StoreError(f"unknown item {repo}#{number}")
        if row[5] != "open":
            raise StoreError(f"item {repo}#{number} is not open")
        if row[14]:
            raise ExternalItem(f"item {repo}#{number} is external: read-only")
        return row

    def claim(self, repo, number, agent, host, *, now, epoch=None):
        """Decide one claim in a single transaction, zero tracker calls.
        The item must exist, be open and not external. A second claimant
        gets ``Claimed`` naming the holder; the same agent claiming again
        is idempotent. Each new owner after a release gets a strictly
        higher epoch. In hub mode the pass adopts the hub receipt's
        ``epoch`` instead of minting, so there is still one minter: a
        passed epoch is stored as the fencing token, never minted
        beside, and anything but a positive integer is ``StoreError``."""
        if epoch is not None and (
            isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1
        ):
            raise StoreError(
                f"adopted epoch {epoch!r} for {repo}#{number} must be a positive integer"
            )
        with _txn(self._conn):
            self._require_writable(repo, number)
            row = self._conn.execute(
                "SELECT agent, host, epoch, claimed_at FROM claims WHERE repo=? AND number=?",
                (repo, number),
            ).fetchone()
            if row is not None and row[0] and row[0] != agent:
                raise Claimed(f"item {repo}#{number} is claimed by {row[0]}")
            if row is not None and row[0] == agent:
                if epoch is not None and epoch != row[2]:
                    self._conn.execute(
                        "UPDATE claims SET epoch=?, claimed_at=? WHERE repo=? AND number=?",
                        (epoch, now, repo, number),
                    )
                    if self.pipeline_get(repo, number) is None:
                        self.pipeline_set(repo, number, "working", now=now)
                    return Claim(repo, number, row[0], row[1], epoch, now)
                if self.pipeline_get(repo, number) is None:
                    self.pipeline_set(repo, number, "working", now=now)
                return Claim(repo, number, row[0], row[1], row[2], row[3])
            kept = epoch if epoch is not None else (row[2] if row is not None else 0) + 1
            self._conn.execute(
                "INSERT INTO claims(repo, number, agent, host, epoch, claimed_at)"
                " VALUES(?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(repo, number) DO UPDATE SET agent=excluded.agent,"
                " host=excluded.host, epoch=excluded.epoch,"
                " claimed_at=excluded.claimed_at",
                (repo, number, agent, host, kept, now),
            )
            self._conn.execute(
                "INSERT INTO outbox(repo, number, field, value, created_at,"
                " attempts, state, reason) VALUES(?, ?, ?, ?, ?, 0, ?, '')",
                (repo, number, "agent", _canon(agent), now, QUEUED),
            )
            self._conn.execute(
                "UPDATE items SET confidence=? WHERE repo=? AND number=?",
                (PENDING, repo, number),
            )
            self._pipeline_ensure_working(repo, number, now=now)
            return Claim(repo, number, agent, host, kept, now)

    def refresh_claim(self, repo, number, agent, epoch, *, now):
        """Refresh a held claim's heartbeat without changing its owner.

        Only the holder with the matching epoch can refresh; anyone
        else gets ``Claimed``, which also covers a missing or empty
        claim row. The item must exist, be open and not external, like
        every other claim write. The update moves ``claimed_at`` to
        ``now`` and leaves the epoch alone, so a later release by the
        same holder still matches while the orphan rule defers to the
        refreshed heartbeat.
        """
        with _txn(self._conn):
            self._require_writable(repo, number)
            held = self._conn.execute(
                "SELECT agent, host, epoch, claimed_at FROM claims WHERE repo=? AND number=?",
                (repo, number),
            ).fetchone()
            if held is None or not held[0] or held[0] != agent or held[2] != epoch:
                holder = held[0] if held and held[0] else "nobody"
                raise Claimed(f"item {repo}#{number} is held by {holder}")
            self._conn.execute(
                "UPDATE claims SET claimed_at=? WHERE repo=? AND number=?",
                (now, repo, number),
            )
            if self.pipeline_get(repo, number) is None:
                self.pipeline_set(repo, number, "working", now=now)
            return Claim(repo, number, held[0], held[1], held[2], now)

    def release(self, repo, number, agent, epoch, *, now):
        """Release a held claim. Only the holder with the matching epoch
        can release; anyone else gets ``Claimed``. The claim row is
        always cleared so claims never strand; on a closed or external
        item nothing is enqueued and the item is not marked pending."""
        with _txn(self._conn):
            row = self._row(repo, number)
            if row is None or row[2] != "issue":
                raise StoreError(f"unknown item {repo}#{number}")
            held = self._conn.execute(
                "SELECT agent, host, epoch, claimed_at FROM claims WHERE repo=? AND number=?",
                (repo, number),
            ).fetchone()
            if held is None or not held[0] or held[0] != agent or held[2] != epoch:
                holder = held[0] if held and held[0] else "nobody"
                raise Claimed(f"item {repo}#{number} is held by {holder}")
            self._conn.execute(
                "UPDATE claims SET agent='', host='', claimed_at=? WHERE repo=? AND number=?",
                (now, repo, number),
            )
            if row[5] != "open" or row[14]:
                self._set_confidence(repo, number)
                return
            self._conn.execute(
                "INSERT INTO outbox(repo, number, field, value, created_at,"
                " attempts, state, reason) VALUES(?, ?, ?, ?, ?, 0, ?, '')",
                (repo, number, "agent", "", now, QUEUED),
            )
            self._conn.execute(
                "UPDATE items SET confidence=? WHERE repo=? AND number=?",
                (PENDING, repo, number),
            )

    def adopt_claim(self, repo, number, agent, *, epoch, now):
        """Adopt the tracker's claim into a row with no local claim state.
        One transaction: the insert happens only when no claim row exists
        and no agent write is queued or sent for the item. The host is
        unknown after a lost store, so it stays empty; the caller passes a
        recovery epoch (``int(now)``), strictly higher than any
        counter-based epoch a previous store handed out, so a stale
        holder's release is refused. Nothing is enqueued: the tracker
        already shows the claim, and confidence stays as the upsert left
        it. Returns False, never raises, when a claim row exists, the
        item is unknown, not a ticket, external or closed, or an agent
        write is already queued or sent."""
        with _txn(self._conn):
            row = self._row(repo, number)
            if row is None or row[2] != "issue" or row[5] != "open" or row[14] or not agent:
                return False
            held = self._conn.execute(
                "SELECT agent FROM claims WHERE repo=? AND number=?",
                (repo, number),
            ).fetchone()
            if held is not None:
                return False
            busy = self._conn.execute(
                "SELECT 1 FROM outbox WHERE repo=? AND number=? AND field='agent'"
                " AND state IN (?, ?) LIMIT 1",
                (repo, number, QUEUED, SENT),
            ).fetchone()
            if busy is not None:
                return False
            self._conn.execute(
                "INSERT INTO claims(repo, number, agent, host, epoch, claimed_at)"
                " VALUES(?, ?, ?, '', ?, ?)",
                (repo, number, agent, epoch, now),
            )
            self._pipeline_ensure_working(repo, number, now=now)
            return True

    def enqueue(self, repo, number, field, value, *, now):
        """Queue one coordination write and mark the item pending. Only
        korapy-owned fields (``AGENT_FIELDS``) are queued; anything else
        is a caller bug. Refused for external items."""
        with _txn(self._conn):
            if field not in AGENT_FIELDS:
                raise StoreError(f"unknown coordination field {field!r}")
            self._require_writable(repo, number)
            cur = self._conn.execute(
                "INSERT INTO outbox(repo, number, field, value, created_at,"
                " attempts, state, reason) VALUES(?, ?, ?, ?, ?, 0, ?, '')",
                (repo, number, field, _canon(value), now, QUEUED),
            )
            self._conn.execute(
                "UPDATE items SET confidence=? WHERE repo=? AND number=?",
                (PENDING, repo, number),
            )
            return OutboxRow(
                cur.lastrowid,
                repo,
                number,
                field,
                _canon(value),
                now,
                0,
                QUEUED,
                "",
            )

    def mark_sent(self, _id):
        """The mirror pass pushed the write: settle it and refresh confidence."""
        with _txn(self._conn):
            row = self._conn.execute(
                "SELECT repo, number FROM outbox WHERE id=?", (_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown outbox row {_id}")
            self._conn.execute("UPDATE outbox SET state=? WHERE id=?", (SENT, _id))
            self._set_confidence(row[0], row[1])

    def mark_dropped(self, _id, reason):
        """Drop a queued write and refresh the item's confidence."""
        with _txn(self._conn):
            row = self._conn.execute(
                "SELECT repo, number FROM outbox WHERE id=?", (_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown outbox row {_id}")
            self._conn.execute(
                "UPDATE outbox SET state=?, reason=? WHERE id=?",
                (DROPPED, reason, _id),
            )
            self._set_confidence(row[0], row[1])

    def rename_repo(self, old, new):
        """Move every ``old`` key to ``new`` across the keyed tables.

        One transaction: items, claims (agent and epoch kept, so the
        fencing token survives the move), the outbox (queued, sent and
        dropped rows alike, so settled history stays coherent), the
        sync cursors and the last-set Status records (``status_sets``,
        so a later move is still seen as a person's). An unknown ``old``
        moves nothing and reports zero
        counts, so a second run is a no-op (even with ``new`` holding
        the moved rows); an ``old`` that still holds rows while ``new``
        does too refuses with ``RenameRefused`` instead of merging two
        repositories.
        """
        with _txn(self._conn):
            counts = self.rename_counts(old)
            if not sum(counts.values()):
                return counts
            for table in RENAME_TABLES:
                present = self._conn.execute(
                    f"SELECT 1 FROM {table} WHERE repo=? LIMIT 1", (new,)
                ).fetchone()
                if present is not None:
                    raise RenameRefused(
                        f"{new} already holds store rows: refusing a merge of two repositories"
                    )
            for table in RENAME_TABLES:
                self._conn.execute(f"UPDATE {table} SET repo=? WHERE repo=?", (new, old))
            return counts

    def backup_into(self, path):
        """Snapshot the store into ``path`` with ``VACUUM INTO``.

        The snapshot reads a consistent image even beside a live
        store; the path must not exist yet, so a backup never
        clobbers one. ``VACUUM INTO`` takes no bound filename, so the
        path rides as a quoted literal. The backup lands owner-only
        like the store itself: ``VACUUM INTO`` follows the process
        umask, so the mode is tightened after the copy, and a copy
        that cannot be tightened is removed again, so no world-readable
        residue stays beside the store. A copy the database cannot
        finish is removed again too, so a partial file never poses as
        the day's backup, unless the target was already there: a lost
        backup-name race against a concurrent opener leaves the
        winner's backup intact, since ``VACUUM INTO`` never overwrites
        an existing file and only our own partial may go. The race is
        read from the error message and the stable error code together,
        so a reworded message still keeps the winner's backup. A
        code-only match is weak, since the generic code also covers
        genuine mid-copy failures, so the kept target must open as a
        database or it goes too. Raises ``StoreError`` when the snapshot
        cannot be written or protected.
        """
        literal = "'" + str(path).replace("'", "''") + "'"
        existed = os.path.exists(path)
        try:
            self._conn.execute(f"VACUUM INTO {literal}")
        except sqlite3.Error as err:
            if not existed and (
                not _vacuum_target_taken(err)
                or (not _vacuum_message_taken(err) and not _backup_candidate_is_database(path))
            ):
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise StoreError(f"cannot back up the board store into {path}: {err}") from err
        try:
            os.chmod(path, paths.FILE_MODE)
        except OSError as err:
            try:
                os.remove(path)
            except OSError:
                pass
            raise StoreError(f"cannot protect the board backup at {path}: {err}") from err
        return path

    def mark_dirty(self, _id, reason):
        """A push failed: count the attempt and flag the item dirty. The
        write stays queued for the next mirror pass."""
        with _txn(self._conn):
            row = self._conn.execute(
                "SELECT repo, number FROM outbox WHERE id=?", (_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"unknown outbox row {_id}")
            self._conn.execute(
                "UPDATE outbox SET attempts=attempts+1, reason=? WHERE id=?",
                (reason, _id),
            )
            self._conn.execute(
                "UPDATE items SET confidence=? WHERE repo=? AND number=?",
                (DIRTY, row[0], row[1]),
            )


def _backup_before_migrate(store, target):
    """Snapshot the store beside itself before migrating, and prune old backups.

    Proof before removal: a migration rewrites the database file, so
    the pre-migration image is kept first and a failed backup fails
    closed instead of migrating.
    """
    from korapy import reponame

    candidate = reponame.fresh_backup_path(target, time.time())
    store.backup_into(candidate)
    reponame.prune_backups(os.path.dirname(target) or ".")
    return candidate


def maybe_daily_backup(store, target, now=None):
    """Write today's routine backup beside ``target`` when none exists.

    At most one routine backup per UTC day: a migration or rename
    backup from today already covers it. Prunes by retention after
    writing, so the directory never holds more than the kept
    backups. Returns the new path, or None when today is already
    covered. Best effort, unlike the migration backup: a failed
    routine copy is skipped and the open proceeds, because the store
    itself is healthy and a concurrent opener may hold the only
    backup lock. The migration backup stays fail-closed instead,
    since a migration rewrites the file. The skip is silent by
    design: no log, counter or doctor row records it, and the failed
    copy leaves no residue, so the next open simply retries. A gap
    only matters at restore time, when the open error names the
    newest backup that did succeed.
    """
    from korapy import reponame

    moment = time.time() if now is None else now
    directory = os.path.dirname(target) or "."
    if not reponame.daily_backup_due(directory, moment):
        return None
    candidate = reponame.fresh_backup_path(target, moment)
    try:
        store.backup_into(candidate)
    except StoreError:
        return None
    reponame.prune_backups(directory)
    return candidate


def _recovery_hint(target):
    """The resync-and-backup line for an unusable store.

    Names the rebuild command and the newest backup beside the store,
    so an operator who just saw every pass exit 4 knows the way back.
    """
    from korapy import reponame

    newest = reponame.newest_backup(os.path.dirname(target) or ".")
    if newest is None:
        return "no backup is present: rebuild the store with `korapy sync --resync`"
    return f"restore the newest backup {newest} or rebuild the store with `korapy sync --resync`"


def open_store(path=None):
    """Open the board store, creating it owner-only when missing, and
    tightening a pre-existing file to owner-only on every open. A newer
    or unknown schema version, or a corrupt file, fails closed with
    ``StoreError`` instead of being recreated. Opening an already
    current store also leaves today's routine backup beside it on a
    best-effort basis, and every failure names the rebuild command
    and the newest backup."""
    target = path if path is not None else db_path()
    parent = os.path.dirname(target)
    if parent:
        paths.ensure_dir(parent)
    if not os.path.exists(target):
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, paths.FILE_MODE)
        os.close(fd)
    os.chmod(target, paths.FILE_MODE)
    try:
        conn = sqlite3.connect(target, timeout=_BUSY_TIMEOUT_MS / 1000)
    except sqlite3.Error as err:
        raise StoreError(f"cannot open board store {target}: {err}; {_recovery_hint(target)}")
    conn.isolation_level = None
    store = Store(conn)
    try:
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as err:
            raise StoreError(
                f"board store {target} is not a database: {err}; {_recovery_hint(target)}"
            )
        if version == 0:
            with _txn(conn):
                _migrate(conn)
        elif version in (1, 2, 3, 4, 5, 6, 7, 8, 9):
            _backup_before_migrate(store, target)
            with _txn(conn):
                if version <= 1:
                    _migrate_1_to_2(conn)
                if version <= 2:
                    _migrate_2_to_3(conn)
                if version <= 3:
                    _migrate_3_to_4(conn)
                if version <= 4:
                    _migrate_4_to_5(conn)
                if version <= 5:
                    _migrate_5_to_6(conn)
                if version <= 6:
                    _migrate_6_to_7(conn)
                if version <= 7:
                    _migrate_7_to_8(conn)
                if version <= 8:
                    _migrate_8_to_9(conn)
                _migrate_9_to_10(conn)
        elif version != SCHEMA_VERSION:
            raise StoreError(
                f"board store {target} has schema version {version},"
                f" supported {SCHEMA_VERSION}: failing closed;"
                f" {_recovery_hint(target)}"
            )
        else:
            maybe_daily_backup(store, target)
        mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            raise StoreError(
                f"board store {target}: WAL mode is not available here: failing closed;"
                f" {_recovery_hint(target)}"
            )
    except Exception:
        store.close()
        raise
    return store
