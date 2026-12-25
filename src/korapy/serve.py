"""Read-only loopback HTTP API over the fleet state (`korapy serve`).

S1 covers the request router, `GET /v1/snapshot` from `snapshot.build`,
`/v1/version`, `/v1/health`, the JSON error shape and the 405/404 rules.
S2 adds the `serve.*` settings, the token file, the bind rules, CORS and
the `serve` verb. S3 adds the filtered views: `/v1/agents`,
`/v1/quota`, `/v1/capacity`, `/v1/disks`, `/v1/board` and `/v1/tail`.
`GET /v1/projects` names the registered projects, sorted, names only.
S4 adds `/v1/events`, `/v1/journal` (live plus archives, opaque
cursors), and the `/v1/stream` Server-Sent Events over the snapshot
digest, the event queue, and the logbook.
S5 adds the background snapshot build, the generation counter with
`ETag`/`304`, the `Age` and staleness headers, the 503 warming answer,
and the request counters in `/v1/health`.
S6 adds `/v1/timeline`: one ticket's twelve progress steps with real
times from `timeline.build_timeline`, code-folded journal events, and
per-round review rows; the created-time, pull-discovery and check
reads pace through the tracker and forge and cache (created forever,
pulls per ticket, checks per head SHA) with a background refresh, so
a cold view answers from local files with `partial` true instead of
blocking, and everything else reads local files.
Every endpoint reads local files through injected readers, so the API
can never disagree with the CLI. No `gh`, no network, no service
control in this module, except the timeline's own paced and cached
tracker and forge reads (S6 above): `serve.py` itself still names
neither seam. S7 adds `serve install-unit`: the user unit that keeps
the API running under the manager (unit text, install and uninstall
through the one injectable manager seam); the server itself still
reaches no service control.
"""

import argparse
import errno
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import select
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from korapy import (
    board,
    cmdtext,
    coord,
    coordevents,
    drivestate,
    launch,
    projects,
    reviewrecord,
    settings,
    snapshot,
    timeline,
    units,
    webui,
)
from korapy.netbind import is_loopback, is_loopback_host, server_family

OK, NOTHING, RACE, UNREACHABLE, USAGE = 0, 1, 2, 3, 4

#: Seconds between background snapshot rebuilds. The one owner
#: for the default used by the setting, `_State`, and `make_server`.
SNAPSHOT_TTL_S_DEFAULT = 2

settings.register("serve.bind", str, "127.0.0.1", "address to bind (default 127.0.0.1, loopback)")

#: The fixed default dashboard port: unprivileged, with no IANA
#: assignment, and clear of the common dev defaults (3000, 5000,
#: 8000, 8080), so one bookmarked address works on a fresh host.
#: The single source for the `serve.port` default and the `--port`
#: help text below: an agreement test pins them to this constant.
SERVE_PORT_DEFAULT = 8420

#: Seconds the doctor and the loop wait for the local health read: a
#: bound on the report, never a second slow read beside the server's
#: own. The single source for the doctor's snapshot timeout below.
SERVE_READ_TIMEOUT_S = 2.0

settings.register(
    "serve.port",
    int,
    SERVE_PORT_DEFAULT,
    "port to bind (default 8420, a fixed unprivileged port with no common clash; "
    "0 picks a free port for a second or throwaway instance)",
)
settings.register(
    "serve.origins",
    list,
    [],
    "dashboard origins allowed cross-origin (exact match, never *)",
)
settings.register(
    "serve.snapshot_ttl_s",
    int,
    SNAPSHOT_TTL_S_DEFAULT,
    "seconds between background snapshot rebuilds; every request serves "
    "the last good build instantly and says how old it is",
)
#: Default cap for one tail read. The single source for the setting
#: default, the `_State` default, and the `make_server` default below:
#: an agreement test pins all three to this constant.
TAIL_MAX_DEFAULT = 200

#: Default bound for concurrent streams. The single source, like the
#: tail cap above: an agreement test pins the setting and the
#: `make_server` defaults to this constant.
MAX_STREAMS_DEFAULT = 20

settings.register(
    "serve.tail_max", int, TAIL_MAX_DEFAULT, "maximum activity lines one tail read returns"
)
settings.register(
    "serve.max_streams",
    int,
    MAX_STREAMS_DEFAULT,
    "concurrent stream connections before the server sheds with 503",
)


class ServeError(Exception):
    """A serve option or token file is unusable (exit 4)."""

    exit_code = 4


#: The API major version, carried in the path (`/v1/`) and `/v1/version`.
API_VERSION = 1

#: Snapshot sections whose `{"error"}` body marks the server degraded.
#: Read through `snapshot`, the one owner of the section names.
ERROR_SECTIONS = snapshot.ERROR_SECTIONS

#: Board rows one listing returns unless `?limit=` says otherwise.
BOARD_LIMIT_DEFAULT = 100

#: Board rows one listing never returns more than; a larger `?limit=` clamps.
BOARD_LIMIT_MAX = 1000

#: Journal entries one page returns unless `?limit=` says otherwise.
JOURNAL_LIMIT_DEFAULT = 100

#: Journal entries one page never returns more than; a larger `?limit=` clamps.
JOURNAL_LIMIT_MAX = 1000

#: Activity entries one listing returns unless `?limit=` says otherwise.
#: The board route's default: one rule paces every list view, so the
#: agreement is derived, never repeated.
ACTIVITY_LIMIT_DEFAULT = BOARD_LIMIT_DEFAULT

#: Activity entries one listing never returns more than; a larger `?limit=` clamps.
#: The board route's max, derived for the same reason.
ACTIVITY_LIMIT_MAX = BOARD_LIMIT_MAX

#: Stream topics: the snapshot digest, one project's event queue, and
#: one project's logbook. `?topics=` names a comma-separated subset.
STREAM_TOPICS = ("snapshot", "events", "journal")

#: Seconds between stream store polls. stdlib has no inotify, so the
#: short poll is the mechanism (the `coordevents.WAIT_POLL_S` pattern);
#: this is the stream's own cadence, not that constant's, so tuning
#: `coord wait` never retunes the stream.
STREAM_POLL_S = 0.2

#: Seconds between stream heartbeat comments when nothing changed.
STREAM_HEARTBEAT_S = 15.0

#: Seconds a shed stream asks the client to wait before retrying.
#: Polling covers every fact, so a shed stream loses nothing.
STREAM_RETRY_AFTER_S = 1

#: The generic 500 body: the detail goes to stderr, never the wire.
UNAVAILABLE = "snapshot unavailable"

#: The 503 body before the first build lands: the server is up but has
#: nothing to serve yet. A request never waits for a build; the first
#: one after start answers this with a `Retry-After` instead.
WARMING = "warming"

#: Seconds a warming client waits before retrying the snapshot.
WARM_RETRY_AFTER_S = 1

#: The generic 500 body for the dashboard routes: kept distinct from
#: `UNAVAILABLE` so an assets failure never sends the operator to
#: snapshot debugging. The detail goes to stderr, never the wire.
UI_UNAVAILABLE = "dashboard unavailable"

#: The generic 401 body: the presented value is never logged.
UNAUTHORIZED = "unauthorized"

#: The generic 421 body for a non-loopback Host header on a bind
#: with no token: the value is echoed to stderr (it is routing data,
#: never a secret) and never reaches the wire beyond this fixed body.
MISDIRECTED = "misdirected"


def _err(text: str) -> None:
    print(f"korapy serve: {text}", file=sys.stderr)


def check_bind(bind: str, port: object, *, allow_remote: bool, has_token: bool) -> str | None:
    """Why the server must refuse to start, or None when it may listen.

    Section 3 refusal order: a bad port, then a non-loopback bind without
    `--allow-remote`, then a non-loopback bind without a token file.
    A loopback bind needs no token file: every request must instead
    carry a loopback Host, or it answers 421 before routing or auth.
    """
    # `object` on purpose: misuse reads as a refused port (fail closed),
    # never a bare `TypeError`, and the guard below stays live, not dead.
    if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
        return f"serve port {port!r} must be 0-65535"
    if not is_loopback(bind) and not allow_remote:
        return f"non-loopback bind {bind!r} needs --allow-remote and a token file"
    if not is_loopback(bind) and not has_token:
        return f"non-loopback bind {bind!r} needs a readable token file (mint one with --new-token)"
    return None


def check_origins(origins) -> str | None:
    """Why the configured origins must refuse startup, or None.

    Exact matches only: a wildcard entry could be echoed back as `*`,
    so any entry holding one refuses instead.
    """
    for origin in origins or ():
        if not isinstance(origin, str) or not origin or "*" in origin:
            return f"serve origin {origin!r} is not an exact match (no wildcards)"
    return None


def startup_lines(
    host: str | bytes | bytearray,
    port: int,
    *,
    token_required: bool = False,
    token_path: str = "",
) -> list[str]:
    """Stdout lines announcing a bound server: the dashboard address.

    A concrete bind prints a clickable URL for the real bound port
    (an ephemeral `--port 0` included: the caller passes what the
    socket bound, never the requested 0). A wildcard bind (`0.0.0.0`
    or `::`) has no address a client can open, so it prints the bind
    and names the address the client should use instead. When a token
    is required the last line names the token file (never its
    content) and says the page asks for it once.
    """
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    text = str(host or "")
    if text in ("0.0.0.0", "::"):
        lines = [
            f"korapy serve: listening on {text}:{port}; "
            f"open http://<this host's name or LAN address>:{port}/ in a browser",
        ]
    else:
        shown = f"[{text}]" if ":" in text else text
        lines = [f"korapy serve: dashboard at http://{shown}:{port}/"]
    if token_required:
        lines.append(
            f"korapy serve: a token is required; it lives in {token_path}, "
            "and the page asks for it once",
        )
    return lines


def read_token(path: str) -> str | None:
    """The bearer token in `path`, stripped; None when there is no file.

    Read at call time, so a minted or replaced file applies without a
    restart. An unreadable file raises: the caller fails closed.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError as err:
        raise ServeError(f"cannot read token file {path}: {err}") from None
    return text.strip() or None


def mint_token(path: str) -> None:
    """Write a fresh bearer token to `path`, owner-only.

    The only write the verb ever does, to its own file. Refuses when the
    file already exists: replacing a live credential must be explicit.
    The token is returned to no one; the caller never prints it.
    """
    from korapy import paths as paths_mod

    parent = os.path.dirname(path)
    if parent:
        try:
            paths_mod.ensure_dir(parent)
        except OSError as err:
            raise ServeError(f"cannot create token dir {parent}: {err}") from None
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, paths_mod.FILE_MODE)
    except FileExistsError:
        raise ServeError(f"token file {path} already exists") from None
    except OSError as err:
        raise ServeError(f"cannot mint token file {path}: {err}") from None
    try:
        with paths_mod.open_fd(fd, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_hex(32) + "\n")
        os.chmod(path, paths_mod.FILE_MODE)
    except OSError as err:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise ServeError(f"cannot mint token file {path}: {err}") from None


def token_file_warning(path: str) -> str | None:
    """Why `path` warns on stderr, or None when it is private or missing."""
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return None
    if mode & 0o077:
        return f"token file {path} is readable beyond its owner (chmod 600)"
    return None


def read_tail(repo: str, number: int, last: int) -> str:
    """The ticket's rendered activity lines, through `launch.tail`.

    The production tail reader: `?repo=` reads through
    `timeline.resolve_route_repo`, the one route-repo resolver the
    timeline and peek routes share, so either the short entry name
    or the snapshot's tracker spelling reaches the owning project's
    checkout; a spelling no project owns falls back to the
    checkout-relative target, the `korapy tail` rule. The quota pool
    is empty on purpose, so a read never touches the quota ledger
    and the read-only promise holds. Raises `launch.LaunchError`
    when the ticket has nothing to show, `settings.SettingsError`
    when the repo names no known target, and `timeline.RepoUnknown`
    when no checkout knows it either. The tail handler maps all three
    to a 404.
    """
    root, short, _tracker = timeline.resolve_route_repo(repo)
    tgt = launch.target(root, short)
    out = io.StringIO()
    launch.tail(tgt, number, last=last, out=out, pool_fn=lambda: [])
    return out.getvalue()


def read_peek(repo: str, number: int, last: int | None, role: str | None = None) -> dict:
    """The ticket's peek document, through the one peek reader.

    The production peek reader: `?repo=` reads through
    `timeline.resolve_route_repo`, the one route-repo resolver the
    timeline and tail routes share, so either the short entry name
    or the snapshot's tracker spelling reaches the ticket's session
    files; a spelling no checkout knows reads as given, the
    `not-available` miss. `peek.peek_for_ticket` reads the session
    files, bounded on bytes and entries (on lines for an explicit
    `last`), with no quota-ledger touch (the peek never calls
    `launch.tail`). A missing or unreadable session reads
    `not-available` inside the document, never an exception, so the
    handler answers it as a 200.
    """
    from korapy import peek

    try:
        _root, short, _tracker = timeline.resolve_route_repo(repo)
    except timeline.RepoUnknown:
        wanted = repo
    else:
        wanted = short
    return peek.peek_for_ticket(wanted, number, role, last=last)


def read_project_events(project: str) -> list:
    """All event queue rows for one project, oldest first.

    The production events reader: the project root comes from
    `coord.project_root`, the one owner of project state paths, and
    the rows from `coordevents.read_events`. Raises
    `coord.UsageError` when the name is not a project.
    """
    return coordevents.read_events(coord.project_root(project))


def _read_jsonl_rows(path: str) -> list:
    """Dict rows from one JSONL file, oldest first.

    Reads through `coord._parse_entry`, the one rule for journal
    lines, so archive and live reads never diverge: blank,
    unparseable and non-dict lines drop out, and a hand edit never
    breaks a read.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        row = coord._parse_entry(line)
        if row is not None:
            rows.append(row)
    return rows


def read_project_journal(project: str) -> list:
    """One project's logbook entries, oldest first: archives, then live.

    The production journal reader: archive names come from
    `coord.journal_archive_names`, the one owner of dated archive
    listing, and the live file from `coord.read_entries`. Rotation
    moves entries from live to archives but keeps the union, so an
    index cursor into the combined list stays continuous across a
    rotation. Raises `coord.UsageError` when the name is not a
    project.
    """
    root = coord.project_root(project)
    directory = os.path.join(root, coord.LEASE_DIRNAME)
    entries = []
    for name in coord.journal_archive_names(directory):
        entries.extend(_read_jsonl_rows(os.path.join(directory, name)))
    entries.extend(coord.read_entries(root))
    return entries


def _resolved_at_epoch(row: dict) -> float | None:
    """Epoch seconds of a row's `resolved_at`, or None when absent or unparseable.

    Reads through `coordevents.resolved_at_epoch`, the one parser for
    resolved stamps, so the served filter and queue pruning agree.
    """
    return coordevents.resolved_at_epoch(row.get("resolved_at"))


def _event_row(row: dict) -> dict:
    """One queue row as the API shows it: identity, cause, and timing."""
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "ref": row.get("ref"),
        "evidence": row.get("evidence"),
        "state": row.get("state"),
        "first_seen": row.get("first_seen"),
        "resolved_at": row.get("resolved_at"),
    }


def _activity_epoch(value) -> float | None:
    """Epoch seconds of an activity `at` stamp, or None when absent or unparseable.

    Reads through `coordevents.resolved_at_epoch`, the one parser for
    resolved stamps, so the merged feed, the served filter, and queue
    pruning agree on time. Journal `at` stamps share the same ISO
    shape, so one parser serves both sources.
    """
    return coordevents.resolved_at_epoch(value)


def _activity_kept(row, since) -> bool:
    """Whether one activity row survives `?since=`. Pure.

    The one served-filter rule, read by both the merged feed and
    fixture mode so a boundary change can never split them: rows
    that are not dicts never survive, timeless rows (absent or
    unparseable `at`) always do, and dated rows stay at or after
    the cutoff.
    """
    if not isinstance(row, dict):
        return False
    if since is None:
        return True
    epoch = _activity_epoch(row.get("at"))
    return epoch is None or epoch >= since


def _journal_activity_row(project: str, entry: dict) -> dict:
    """One logbook entry as the merged feed shows it: the entry plus its project."""
    return {
        "project": project,
        "source": "journal",
        "at": entry.get("at"),
        "holder": entry.get("holder"),
        "generation": entry.get("generation"),
        "kind": entry.get("kind"),
        "refs": entry.get("refs"),
        "text": entry.get("text"),
    }


def _event_activity_row(project: str, row: dict) -> dict:
    """One resolved queue row as the merged feed shows it: the row plus its project."""
    resolved = row.get("resolved_at")
    return {
        "project": project,
        "source": "event",
        "at": resolved,
        "id": row.get("id"),
        "kind": row.get("kind"),
        "ref": row.get("ref"),
        "evidence": row.get("evidence"),
        "state": row.get("state"),
        "first_seen": row.get("first_seen"),
        "resolved_at": resolved,
    }


def _activity_sort_key(row: dict) -> tuple:
    """The merged-feed order: newest first, timeless last, then a stable tie-break."""
    epoch = _activity_epoch(row.get("at"))
    return (
        epoch is None,
        -(epoch or 0.0),
        str(row.get("project") or ""),
        str(row.get("source") or ""),
        str(row.get("kind") or ""),
        str(row.get("text") or row.get("id") or ""),
    )


def merge_activity(
    journal_by_project: dict,
    events_by_project: dict,
    since: float | None,
) -> list:
    """The merged feed over every registered project, newest first. Pure.

    `journal_by_project` maps each project to its logbook entries
    (oldest first); `events_by_project` maps each project to its full
    queue rows. Only resolved events join the feed: unresolved rows
    stay on `/v1/events` until they resolve. Entries with an
    unparseable time sort last and survive `since`, the served-filter
    rule that an unreadable time never hides a row. Malformed rows
    (non-dicts) drop out, like the journal and stream readers.
    """
    rows = []
    for project in sorted(journal_by_project or {}):
        for entry in journal_by_project[project] or ():
            if not isinstance(entry, dict):
                continue
            rows.append(_journal_activity_row(project, entry))
    for project in sorted(events_by_project or {}):
        for row in events_by_project[project] or ():
            if not isinstance(row, dict):
                continue
            if not row.get("resolved_at"):
                continue
            rows.append(_event_activity_row(project, row))
    rows = [row for row in rows if _activity_kept(row, since)]
    return sorted(rows, key=_activity_sort_key)


def _sort_shipped(rows: list) -> list:
    """Shipped rows newest first, then a stable repo/number tie-break. Pure."""
    return sorted(
        [row for row in rows or () if isinstance(row, dict)],
        key=lambda row: (
            -(row.get("merged_at") if isinstance(row.get("merged_at"), (int, float)) else 0.0),
            str(row.get("repo") or ""),
            row.get("number") if isinstance(row.get("number"), int) else 0,
        ),
    )


def count_review_rounds(repo: str, number: int, sessions_root=None) -> int:
    """How many valid review records back one ticket: its shipped rounds.

    Reads through `reviewrecord.all_records`, the one public scan for
    record validity, so the shipped count and the merge gate grade the
    same files. This is the valid-record count, not the ticket attempt
    `round` (`tickets._round`: 1 plus the fix rounds the reviews asked
    for). An unreadable or missing reviews dir, or a mistyped ticket
    identity, reads as zero rounds.
    """
    try:
        return len(reviewrecord.all_records(repo, number, sessions_root))
    except (TypeError, ValueError, OSError):
        return 0


def read_shipped() -> list:
    """Merged tickets with merge time and review rounds, newest first.

    The production shipped reader, local records only: closed board
    rows for the merge (merge time is `tracker_updated_at`, falling
    back to `fetched_at` when the listing carries no merge time) plus
    the review-record count for rounds. No tracker or forge call, so a
    dashboard that polls forever never touches the GitHub budget.
    """
    with board.open_store() as store:
        items = store.items(state="closed")
    rows = []
    for item in items or ():
        merged_at = getattr(item, "tracker_updated_at", 0.0)
        if not isinstance(merged_at, (int, float)) or merged_at <= 0:
            merged_at = getattr(item, "fetched_at", 0.0)
        if not isinstance(merged_at, (int, float)):
            merged_at = 0.0
        rows.append(
            {
                "repo": getattr(item, "repo", ""),
                "number": getattr(item, "number", 0),
                "title": getattr(item, "title", "") or "",
                "merged_at": merged_at,
                "rounds": count_review_rounds(
                    getattr(item, "repo", ""), getattr(item, "number", 0)
                ),
            }
        )
    return _sort_shipped(rows)


def fixture_activity(path: str) -> dict:
    """The fixture file's `activity` entry: canned feed plus shipped list.

    Fixture mode: the activity route answers this instead of the live
    host, so the page can be developed, tested, and screenshotted
    without a running fleet. A missing `activity` object reads as
    empty lists, like a fixture without a `peek` object answers every
    ticket as not-available. The file loads once here through
    `_read_fixture_object`, the one fail-closed fixture read, never
    per request.
    """
    doc = _read_fixture_object(path)
    table = doc.get("activity")
    if not isinstance(table, dict):
        table = {}
    entries = table.get("entries")
    shipped = table.get("shipped")
    return {
        "entries": list(entries) if isinstance(entries, list) else [],
        "shipped": list(shipped) if isinstance(shipped, list) else [],
    }


#: Volatile stamps the change token ignores: the serving host stamps a
#: fresh `now`, the fleet header's local-time `now_iso`, and per-reading
#: `read_at` on every build, which is staleness data, not a store change.
#: Dropping them keeps an idle stream idle until real content moves.
VOLATILE_KEYS = frozenset({"now", "now_iso", "read_at"})


def _stable(obj):
    """A copy of `obj` without the volatile stamps, at every depth."""
    if isinstance(obj, dict):
        return {key: _stable(value) for key, value in obj.items() if key not in VOLATILE_KEYS}
    if isinstance(obj, (list, tuple)):
        return [_stable(value) for value in obj]
    return obj


def _digest(obj) -> str:
    """Short stable-content hash: the stream's change token for full-state topics."""
    return hashlib.sha256(json.dumps(_stable(obj), sort_keys=True).encode("utf-8")).hexdigest()[:12]


def _parse_stream_cursor(value: str | None) -> tuple[str | None, str | None, int | None]:
    """A stream cursor split into (topic, position, journal_start).

    The stream mints `snapshot:<digest>`, `events:<digest>`, and
    `journal:<index>` ids; when the journal rides along, full-state
    frames carry its cursor up front (`<index>:snapshot:<digest>`),
    so reconnecting from any frame resumes the log without gaps.
    Anything else reads as (None, None, None). The `?cursor=`
    validator fails fast on one, while a stray `Last-Event-ID` just
    restarts the log at its end, so an auto-reconnect never wedges on
    a cursor the stream did not mint.
    """
    if not value:
        return None, None, None
    parts = value.split(":")
    journal: str | None = None
    if len(parts) == 3 and parts[0].isdigit():
        journal, topic, pos = parts
    elif len(parts) == 2:
        topic, pos = parts
    else:
        return None, None, None
    if topic not in STREAM_TOPICS or not pos:
        return None, None, None
    if topic == "journal":
        try:
            index = int(pos)
        except ValueError:
            return None, None, None
        if index < 0:
            return None, None, None
    if journal is not None:
        return topic, pos, int(journal)
    if topic == "journal":
        return topic, pos, int(pos)
    return topic, pos, None


def _page_int(raw: str | None, name: str, default: int) -> tuple[int, str | None]:
    """A validated paging parameter, or the 400 body when it is unusable.

    Missing reads as `default`; above any maximum clamps at the call
    site, never here. A non-integer or a negative is an error, never a
    silent default: the poller must know its page is not what it asked.
    A present-but-blank value is not an integer, so it errors instead
    of folding to absent.
    """
    if raw is None:
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default, f"{name} {raw!r} is not an integer"
    if value < 0:
        return default, f"{name} {raw!r} must be 0 or more"
    return value, None


def _body_flag(raw: str | None, name: str) -> tuple[bool, str | None]:
    """Whether board rows carry `body` and `extra`, or the 400 body.

    Missing or `1` reads full rows, the reply every existing consumer
    already gets; `0` slims rows for the list view the browser polls.
    Anything else is an error, the paging validators' rule: the poller
    must know its slimming is not what it asked.
    """
    if raw is None or raw == "1":
        return True, None
    if raw == "0":
        return False, None
    return True, f"{name} {raw!r} must be 0 or 1"


def _page_float(raw: str | None, name: str) -> tuple[float | None, str | None]:
    """A validated seconds parameter, or the 400 body when it is unusable.

    Missing reads as None. A non-number, a negative, NaN, or an
    infinity is an error, never a silent default: the caller must know
    its filter is not what it asked, and an infinity would echo into
    the 200 body as bare `Infinity`, which strict JSON parsers reject.
    A present-but-blank value is not a number, so it errors instead of
    folding to absent. `max_age`, `resolved_since`, and the activity
    `since` all read through this one validator.
    """
    if raw is None:
        return None, None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None, f"{name} {raw!r} is not seconds"
    if value < 0 or not math.isfinite(value):
        return None, f"{name} {raw!r} must be 0 or more"
    return value, None


def _board_row(
    item: board.Item,
    fresh: bool,
    claim: board.Claim | None,
    slim: bool = False,
    drift: bool = False,
) -> dict:
    """One board row: the stored item, its freshness, its holder, its drift.

    Slim rows (`body=0`) drop exactly `body` and `extra`: the list
    view never renders them and stops paying their bytes on every
    poll, while every other key stays identical to the full row.
    `drift` marks the cards the board step recorded as out of step
    with their issues, the same verdicts the doctor counts.
    """
    row = asdict(item)
    if slim:
        row.pop("body", None)
        row.pop("extra", None)
    row["fresh"] = fresh
    row["drift"] = drift
    if claim is None:
        row["claim"] = None
    else:
        row["claim"] = {
            "agent": claim.agent,
            "host": claim.host,
            "epoch": claim.epoch,
            "claimed_at": claim.claimed_at,
        }
    return row


def _etag(generation: int) -> str:
    """The ETag for a snapshot generation: the counter, quoted."""
    return f'"{generation}"'


def _fresh_headers(etag: str, now: float) -> tuple:
    """The caching headers for a fresh snapshot-derived reply."""
    return (("ETag", etag), ("Last-Modified", formatdate(now, usegmt=True)))


def _clean_header(text: str, limit: int = 200) -> str:
    """`text` as a header value: ASCII, one line, bounded.

    The stale-build detail rides the `X-Snapshot-Error` header so a
    failed rebuild keeps serving the last good build and still says
    so; control bytes and non-ASCII never reach the wire.
    """
    cleaned = "".join(char if 32 <= ord(char) < 127 else "?" for char in text)
    return cleaned[:limit] or "?"


class _State:
    """One server's injected builders, readers, clock, auth, CORS, cache, stream slots, and counters.

    The snapshot builds in the background and serves instantly
    (stale-while-revalidate): `rebuild` runs one build inline and
    records its duration, `refresh_soon` triggers one background
    rebuild when the cache is missing or older than `snapshot_ttl_s`
    (single-flight, never two builds at once), and `start_background`
    rebuilds immediately and then on the interval so an idle server
    stays fresh. A request never waits for a build: it answers the
    last good build at once (with `Age` and the generation `ETag`,
    plus `X-Snapshot-Error` while the last rebuild failed), 503
    warming before the first build lands, and the generic 500 once a
    build was attempted and failed with nothing to serve.
    """

    def __init__(
        self,
        # `object` on purpose: the handlers below answer 500 on a
        # non-dict builder result instead of crashing (tested), so the
        # `isinstance` guards stay live checks, not dead ones.
        build: Callable[[], object],
        clock: Callable[[], float],
        quiet: bool,
        allowed_origins: tuple[str, ...] = (),
        token_required: bool = False,
        token_reader: Callable[[], str | None] | None = None,
        board_open: Callable[[], board.Store] | None = None,
        projects_fn: Callable[[], list] | None = None,
        tail_fn: Callable[[str, int, int], str] | None = None,
        tail_max: int = TAIL_MAX_DEFAULT,
        peek_fn: Callable[[str, int, "int | None", "str | None"], object] | None = None,
        events_fn: Callable[[str], list] | None = None,
        journal_fn: Callable[[str], list] | None = None,
        shipped_fn: Callable[[], list] | None = None,
        timeline_fn: Callable[[str, int], dict] | None = None,
        activity_fixture: dict | None = None,
        max_streams: int = MAX_STREAMS_DEFAULT,
        stream_poll_s: float = STREAM_POLL_S,
        stream_heartbeat_s: float = STREAM_HEARTBEAT_S,
        snapshot_ttl_s: float = SNAPSHOT_TTL_S_DEFAULT,
        web_assets: dict | None = None,
    ) -> None:
        self.build = build
        self.clock = clock
        self.started = clock()
        self.lock = threading.Lock()
        self.total = 0
        self.not_modified = 0
        self.quiet = quiet
        self.allowed_origins = tuple(allowed_origins)
        self.token_required = token_required
        self.token_reader = token_reader
        self.board_open = board_open
        self.projects_fn = projects_fn
        self.tail_fn = tail_fn
        self.tail_max = tail_max
        self.peek_fn = peek_fn
        self.events_fn = events_fn
        self.journal_fn = journal_fn
        self.shipped_fn = shipped_fn
        self.timeline_fn = timeline_fn
        self.timeline_created: dict = {}
        self.timeline_checks: dict = {}
        self.timeline_pulls: dict = {}
        self.timeline_refreshing: set = set()
        self.timeline_threads: list = []
        self.activity_fixture = dict(activity_fixture) if activity_fixture is not None else None
        self.max_streams = max_streams
        self.live_streams = 0
        self.stream_poll_s = stream_poll_s
        self.stream_heartbeat_s = stream_heartbeat_s
        self.snapshot_ttl_s = snapshot_ttl_s
        self.cached_doc: dict | None = None
        self.cached_at: float | None = None
        self.generation = 0
        self.last_build_s: float | None = None
        self.last_error: str | None = None
        self.building = False
        self._stop = threading.Event()
        self._bg_thread: threading.Thread | None = None
        self.web_assets = web_assets or {}

    def rebuild(self) -> bool:
        """Run one snapshot build inline; True when the cache moved.

        Single-flight: a concurrent build returns False at once, so
        request triggers and the interval loop never stack builds.
        Success replaces the cached document, bumps the generation,
        stamps the duration and clears the last error; failure keeps
        the last good build and records the error for the stale
        header, the health row and the doctor. Never raises.
        """
        with self.lock:
            if self.building:
                return False
            self.building = True
        try:
            start = self.clock()
            try:
                doc = self.build()
            except Exception as exc:  # noqa: BLE001 - a request never drops the connection
                print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
                with self.lock:
                    self.last_error = snapshot.error_text(exc)
                return False
            if not isinstance(doc, dict):
                print(
                    "korapy serve: snapshot builder returned a non-dict document",
                    file=sys.stderr,
                )
                with self.lock:
                    self.last_error = "snapshot builder returned a non-dict document"
                return False
            built_s = max(0.0, self.clock() - start)
            with self.lock:
                self.generation += 1
                self.cached_doc = doc
                self.cached_at = self.clock()
                self.last_build_s = built_s
                self.last_error = None
            return True
        finally:
            with self.lock:
                self.building = False

    def refresh_soon(self) -> None:
        """Trigger one background rebuild when the cache is missing or stale.

        Returns at once: the request serves whatever the cache holds
        (or warming when it holds nothing) while the rebuild runs.
        """
        with self.lock:
            stale = (
                self.cached_doc is None
                or self.cached_at is None
                or self.clock() - self.cached_at >= self.snapshot_ttl_s
            )
            if not stale or self.building:
                return
        thread = threading.Thread(target=self.rebuild, daemon=True)
        thread.start()

    def start_background(self, interval_s: float | None = None) -> None:
        """Rebuild now and then every interval in a daemon thread.

        The interval defaults to `snapshot_ttl_s`: the one cadence for
        demand refreshes and idle refreshes. Idempotent while the loop
        lives; `stop_background` ends it.
        """
        with self.lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._stop.clear()
            gap = interval_s if interval_s is not None else self.snapshot_ttl_s
            thread = threading.Thread(target=self._loop, args=(gap,), daemon=True)
            self._bg_thread = thread
        thread.start()

    def _loop(self, gap: float) -> None:
        self.rebuild()
        while not self._stop.wait(max(0.0, gap)):
            self.rebuild()

    def stop_background(self) -> None:
        """End the background loop, waiting briefly for it to land."""
        with self.lock:
            thread = self._bg_thread
            self._bg_thread = None
        self._stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)

    def timeline_bundle(self, repo: str, number: int) -> dict:
        """The production timeline bundle for one ticket, caches shared.

        The injected `timeline_fn` wins when set (tests); otherwise
        the bundle assembles from local sources plus this server's
        created-time, pull-discovery and check-rollup caches, so a
        cold first view answers instantly with the forge-fed steps
        unknown (`partial` true) instead of blocking on the tracker
        and forge seams. The exception is a ticket no local source
        knows, which costs one synchronous tracker read (never the
        forge) to tell apart from an unknown ticket. A partial answer
        triggers one background refresh that fills the caches for the
        next poll.
        """
        if self.timeline_fn is not None:
            return self.timeline_fn(repo, number)
        bundle = timeline.assemble_bundle(
            repo,
            number,
            now=self.clock(),
            created_cache=self.timeline_created,
            checks_cache=self.timeline_checks,
            pulls_cache=self.timeline_pulls,
            wait_for_forge=False,
        )
        if bundle.get("partial"):
            self.refresh_timeline(repo, number)
        return bundle

    def refresh_timeline(self, repo: str, number: int) -> None:
        """Fill one ticket's forge-fed caches in the background.

        Single-flight per ticket: concurrent cold polls share the one
        refresh instead of stacking GitHub reads. The key is the
        resolved tracker spelling (the caches' own key), so polls
        under different spellings of the same ticket share the one
        refresh too. Returns at once; the request already answered
        from the caches. A refresh that finds nothing (or fails)
        leaves at most a short negative in the caches, so the next
        poll answers from it and only a later poll retries.
        """
        try:
            _root, _short, tracker_repo = timeline.resolve_route_repo(repo)
        except timeline.RepoUnknown:
            tracker_repo = repo
        key = (tracker_repo, number)
        with self.lock:
            if key in self.timeline_refreshing:
                return
            self.timeline_refreshing.add(key)
            self.timeline_threads = [t for t in self.timeline_threads if t.is_alive()]
            thread = threading.Thread(
                target=self._refresh_timeline, args=(repo, number, key), daemon=True
            )
            self.timeline_threads.append(thread)
        thread.start()

    def _refresh_timeline(self, repo: str, number: int, key) -> None:
        """One blocking timeline assembly, for the caches only."""
        try:
            timeline.assemble_bundle(
                repo,
                number,
                now=self.clock(),
                created_cache=self.timeline_created,
                checks_cache=self.timeline_checks,
                pulls_cache=self.timeline_pulls,
                wait_for_forge=True,
            )
        except (timeline.RepoUnknown, timeline.TicketUnknown):
            pass
        except Exception as exc:  # noqa: BLE001 - a refresh never fails a request
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
        finally:
            with self.lock:
                self.timeline_refreshing.discard(key)

    def join_timeline_threads(self, timeout: float = 10.0) -> None:
        """Wait for in-flight timeline refreshes, pruning the list.

        Tests drain the background refresh before their seam fakes go
        away; production never calls this (daemons die with the
        process).
        """
        with self.lock:
            threads = [t for t in self.timeline_threads if t.is_alive()]
        for thread in threads:
            thread.join(timeout=max(0.0, timeout))
        with self.lock:
            self.timeline_threads = [t for t in self.timeline_threads if t.is_alive()]

    def _serve_doc(self) -> tuple:
        """The snapshot for this request: the last good build, instantly.

        Returns `(doc, generation, now, age_s, error)`: `doc` is None
        before the first build lands (`error` None then reads warming,
        set reads the failed-build 500), else the cached document with
        its age in seconds and the last rebuild error (None when the
        last rebuild succeeded). Triggers a background rebuild when
        the cache is missing or stale, but never waits for it.
        """
        with self.lock:
            now = self.clock()
            doc = self.cached_doc
            generation = self.generation
            error = self.last_error
            if doc is None or self.cached_at is None:
                age = None
            else:
                age = max(0.0, now - self.cached_at)
        self.refresh_soon()
        return doc, generation, now, age, error


class _Handler(BaseHTTPRequestHandler):
    """Routes GET to the versioned endpoints; anything else is an error."""

    #: Bound per server by `make_server`: the state this handler answers from.
    server_state: _State

    def log_message(self, format, *args) -> None:  # noqa: A002 - stdlib override keeps the name
        if self.server_state.quiet:
            return
        super().log_message(format, *args)

    def _count(self) -> int:
        state = self.server_state
        with state.lock:
            state.total += 1
            return state.total

    def _echo_origin(self) -> str | None:
        """The request origin when it is configured, else None, never `*`."""
        origin = self.headers.get("Origin")
        if origin and origin != "*" and origin in self.server_state.allowed_origins:
            return origin
        return None

    def _send_json(self, code: int, obj: dict, headers: tuple = ()) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", webui.NO_SNIFF)
        for name, value in headers:
            self.send_header(name, value)
        echo = self._echo_origin()
        if echo is not None:
            self.send_header("Access-Control-Allow-Origin", echo)
        self.end_headers()
        self.wfile.write(body)

    def _send_empty(self, code: int, headers: tuple = ()) -> None:
        self.send_response(code)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("X-Content-Type-Options", webui.NO_SNIFF)
        self.end_headers()

    def _send_bytes(self, code: int, data: bytes, headers: tuple = ()) -> None:
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        echo = self._echo_origin()
        if echo is not None:
            self.send_header("Access-Control-Allow-Origin", echo)
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, code: int, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", webui.NO_SNIFF)
        echo = self._echo_origin()
        if echo is not None:
            self.send_header("Access-Control-Allow-Origin", echo)
        self.end_headers()
        self.wfile.write(body)

    def _query(self) -> dict:
        return dict(parse_qsl(urlsplit(self.path).query, keep_blank_values=True))

    def _denied_host(self) -> bool:
        """Whether the Host header fails the loopback rule: 421 when it does.

        Runs before routing and auth, on UI paths too, but only when
        no token is required (a loopback bind): a rebinding page
        reaches the loopback socket with the attacker's Host, and must
        never reach the shell or a data route. Remote binds keep their
        token rule unchanged and skip this check. The presented Host
        is routing data, never a secret, so it is safe to log; the
        wire still carries only the fixed body.
        """
        state = self.server_state
        if state.token_required:
            return False
        presented = self.headers.get("Host")
        if is_loopback_host(presented):
            return False
        print(f"korapy serve: rejected request for foreign host {presented!r}", file=sys.stderr)
        self._send_json(421, {"error": MISDIRECTED})
        return True

    def _authorized(self) -> bool:
        state = self.server_state
        if not state.token_required:
            return True
        expected = None
        try:
            if state.token_reader is not None:
                expected = state.token_reader()
        except Exception:  # noqa: BLE001 - an unreadable token denies, never breaks the request
            expected = None
        presented = self.headers.get("Authorization")
        ok = False
        if expected and presented and presented.startswith("Bearer "):
            try:
                ok = hmac.compare_digest(presented[len("Bearer ") :], expected)
            except TypeError:
                ok = False
        if not ok:
            print("korapy serve: rejected unauthorized request", file=sys.stderr)
            self._send_json(401, {"error": UNAUTHORIZED})
        return ok

    def _stale_headers(self, etag: str, now: float, age: float, error: str | None) -> tuple:
        """The caching headers for a served build: ETag, age and staleness.

        `Last-Modified` still carries the serve time like before; `Age`
        carries the build's age in whole seconds, so every response says
        how old its build is; `X-Snapshot-Error` names the last rebuild
        failure while the server keeps serving the last good build.
        """
        headers = list(_fresh_headers(etag, now))
        headers.append(("Age", str(int(age or 0))))
        if error is not None:
            headers.append(("X-Snapshot-Error", _clean_header(error)))
        return tuple(headers)

    def _serve_missing(self, error: str | None) -> None:
        """Answer for an empty cache: 503 warming, or the generic 500.

        Warming while no build landed yet (the client retries after a
        second); the generic 500 once a build was attempted and failed,
        with the detail on stderr like every other 500.
        """
        if error is None:
            self._send_json(503, {"error": WARMING}, (("Retry-After", str(WARM_RETRY_AFTER_S)),))
        else:
            self._send_json(500, {"error": UNAVAILABLE})

    def _is_fresh(self, etag: str) -> bool:
        """Whether the client's copy (If-None-Match) is still current."""
        presented = self.headers.get("If-None-Match")
        if presented is None:
            return False
        return any(tag.strip() in (etag, "*") for tag in presented.split(","))

    def _send_not_modified(
        self, etag: str, age: float | None = None, error: str | None = None
    ) -> None:
        """Answer 304 and count it; the client reuses its cached copy.

        Echoes the exact-match origin like `_send_json` does, passed
        through here (not inside `_send_empty`): the 204 preflight path
        supplies its own header, and a blanket echo would emit it twice.
        `age` stamps the served build's age like a 200 does, so a
        client that keeps its copy on 304 still reads how old it is;
        `error` names the last rebuild failure like a 200 does, so a
        polling client never misses that the served build is stale.
        """
        state = self.server_state
        with state.lock:
            state.not_modified += 1
        echo = self._echo_origin()
        headers = [("ETag", etag)]
        if age is not None:
            headers.append(("Age", str(int(age))))
        if error is not None:
            headers.append(("X-Snapshot-Error", _clean_header(error)))
        if echo is not None:
            headers.append(("Access-Control-Allow-Origin", echo))
        self._send_empty(304, tuple(headers))

    def _serve_ui(self) -> None:
        """The dashboard shell: the asset table, exempt from auth but not from Host.

        The loopback Host rule runs before routing, so this exemption
        never serves a rebinding page. Exact table-key lookup only, so
        traversal shapes 404. An empty table (the assets failed to
        load) degrades to the dashboard 500 while the API routes keep
        serving.
        """
        state = self.server_state
        if not state.web_assets:
            print("korapy serve: dashboard assets unavailable", file=sys.stderr)
            self._send_json(500, {"error": UI_UNAVAILABLE})
            return
        path = urlsplit(self.path).path
        if path == webui.CONFIG_PATH:
            self._send_bytes(200, webui.config_body(API_VERSION), webui.config_headers())
            return
        asset = state.web_assets.get(path)
        if asset is None:
            self._send_json(404, {"error": "not found"})
            return
        if self._is_fresh(asset.etag):
            self._send_not_modified(asset.etag)
        else:
            self._send_bytes(200, asset.data, webui.asset_headers(asset))

    def _serve_snapshot(self) -> None:
        doc, generation, now, age, error = self.server_state._serve_doc()
        if doc is None:
            self._serve_missing(error)
            return
        assert generation is not None  # _serve_doc pairs a missing generation with a missing doc
        assert age is not None  # and a missing age the same way
        etag = _etag(generation)
        if self._is_fresh(etag):
            self._send_not_modified(etag, age, error)
        else:
            self._send_json(200, doc, self._stale_headers(etag, now, age, error))

    def _serve_health(self) -> None:
        state = self.server_state
        doc, generation, now, age, error = state._serve_doc()
        if doc is None:
            self._serve_missing(error)
            return
        assert generation is not None  # _serve_doc pairs a missing generation with a missing doc
        assert age is not None  # and a missing age the same way
        degraded = sorted(
            name for name in ERROR_SECTIONS if snapshot.is_error_section(doc.get(name))
        )
        header = doc.get("fleet_header")
        host = header.get("host") if isinstance(header, dict) else None
        with state.lock:
            total = state.total
            not_modified = state.not_modified
            build_s = state.last_build_s
        etag = _etag(generation)
        if self._is_fresh(etag):
            self._send_not_modified(etag, age, error)
            return
        self._send_json(
            200,
            {
                "ok": not degraded,
                "host": host,
                "now": now,
                "uptime_s": now - state.started,
                "requests_total": total,
                "requests_304": not_modified,
                "degraded": degraded,
                "snapshot_age_s": int(age),
                "snapshot_build_s": build_s,
                "snapshot_error": error,
            },
            self._stale_headers(etag, now, age, error),
        )

    def _serve_agents(self) -> None:
        doc, generation, now, age, error = self.server_state._serve_doc()
        if doc is None:
            self._serve_missing(error)
            return
        assert generation is not None  # _serve_doc pairs a missing generation with a missing doc
        assert age is not None  # and a missing age the same way
        etag = _etag(generation)
        if self._is_fresh(etag):
            self._send_not_modified(etag, age, error)
        else:
            self._send_json(
                200,
                {
                    "fleet_header": doc.get("fleet_header"),
                    "agents": doc.get("agents"),
                    "agents_summary": doc.get("agents_summary"),
                },
                self._stale_headers(etag, now, age, error),
            )

    def _serve_section(self, section: str) -> None:
        doc, generation, now, age, error = self.server_state._serve_doc()
        if doc is None:
            self._serve_missing(error)
            return
        assert generation is not None  # _serve_doc pairs a missing generation with a missing doc
        assert age is not None  # and a missing age the same way
        etag = _etag(generation)
        if self._is_fresh(etag):
            self._send_not_modified(etag, age, error)
        else:
            self._send_json(
                200,
                {"now": now, section: doc.get(section)},
                self._stale_headers(etag, now, age, error),
            )

    def _serve_board(self) -> None:
        query = self._query()
        repo = query.get("repo") or None
        state = query.get("state") or None
        label = query.get("label") or None
        full, body_problem = _body_flag(query.get("body"), "body")
        if body_problem is not None:
            self._send_json(400, {"error": body_problem})
            return
        max_age, age_problem = _page_float(query.get("max_age"), "max_age")
        if age_problem is not None:
            self._send_json(400, {"error": age_problem})
            return
        limit, problem = _page_int(query.get("limit"), "limit", BOARD_LIMIT_DEFAULT)
        if problem is None:
            offset, problem = _page_int(query.get("offset"), "offset", 0)
        else:
            offset = 0
        if problem is not None:
            self._send_json(400, {"error": problem})
            return
        limit = min(limit, BOARD_LIMIT_MAX)
        now = self.server_state.clock()
        opener = self.server_state.board_open or board.open_store
        try:
            with opener() as store:
                # One bulk listing with its claims: the listing already
                # carries the read-your-writes overlays, so no per-row
                # re-read; freshness follows the `item` rule from the
                # row's own stamp.
                listed = store.items(repo=repo, state=state, label=label)
                flagged = {
                    (flagged_repo, flagged_number)
                    for flagged_repo, flagged_number, _since in store.drift_flags()
                }
                holders = store.claims_all()
                rows = []
                for item in listed:
                    if max_age is not None and now - item.fetched_at > max_age:
                        fresh = False
                    else:
                        fresh = True
                    rows.append(
                        _board_row(
                            item,
                            fresh,
                            holders.get((item.repo, item.number)),
                            slim=not full,
                            drift=(item.repo, item.number) in flagged,
                        )
                    )
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "board unavailable"})
            return
        self._send_json(
            200,
            {
                "now": now,
                "board": rows[offset : offset + limit],
                "total": len(rows),
                "drift": sum(1 for row in rows if row["drift"]),
                "limit": limit,
                "offset": offset,
            },
        )

    def _serve_projects(self) -> None:
        """The registered project names, sorted, names only.

        A missing registry dir reads as an empty list (a host with
        one unregistered project), never an error. A bad
        registration answers the generic 500 body with the detail on
        stderr, the board route's pattern, so no path, root or
        policy entry point ever reaches the wire.
        """
        reader = self.server_state.projects_fn or projects.load_all
        try:
            found = reader()
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "projects unavailable"})
            return
        self._send_json(200, {"projects": sorted(project.name for project in found)})

    def _serve_tail(self) -> None:
        query = self._query()
        repo = query.get("repo") or None
        raw_number = query.get("number")
        if repo is None or raw_number is None:
            self._send_json(400, {"error": "tail needs ?repo= and ?number="})
            return
        try:
            number = int(raw_number)
        except ValueError:
            self._send_json(400, {"error": f"number {raw_number!r} is not an integer"})
            return
        limit = self.server_state.tail_max
        raw_last = query.get("last")
        if raw_last is not None:
            try:
                limit = int(raw_last)
            except ValueError:
                self._send_json(400, {"error": f"last {raw_last!r} is not an integer"})
                return
            if limit < 1:
                self._send_json(400, {"error": f"last {raw_last!r} must be 1 or more"})
                return
        limit = min(limit, self.server_state.tail_max)
        reader = self.server_state.tail_fn or read_tail
        try:
            text = reader(repo, number, limit)
        except (launch.LaunchError, settings.SettingsError, timeline.RepoUnknown):
            self._send_json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "tail unavailable"})
        else:
            self._send_text(200, text)

    def _serve_peek(self) -> None:
        """The peek pane's document: bounded entries with local stamps.

        Validation mirrors the tail route (the caller must know its
        request is not what it asked), while a missing session is a
        200 `not-available` document, never a 404: the pane states
        the miss in its own words instead of an error body. With no
        `?last=` the reader answers the newest entries; an explicit
        `last` asks for the newest lines instead, clamped to the
        reader's line cap.
        """
        from korapy import peek as peek_module

        query = self._query()
        repo = query.get("repo") or None
        raw_number = query.get("number")
        if repo is None or raw_number is None:
            self._send_json(400, {"error": "peek needs ?repo= and ?number="})
            return
        try:
            number = int(raw_number)
        except ValueError:
            self._send_json(400, {"error": f"number {raw_number!r} is not an integer"})
            return
        limit: int | None = None
        raw_last = query.get("last")
        if raw_last is not None:
            try:
                limit = int(raw_last)
            except ValueError:
                self._send_json(400, {"error": f"last {raw_last!r} is not an integer"})
                return
            if limit < 1:
                self._send_json(400, {"error": f"last {raw_last!r} must be 1 or more"})
                return
            limit = min(limit, peek_module.MAX_LINES)
        role = query.get("role") or None
        reader = self.server_state.peek_fn or read_peek
        try:
            doc = reader(repo, number, limit, role)
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "peek unavailable"})
            return
        if not isinstance(doc, dict) or not isinstance(doc.get("lines", []), list):
            print("korapy serve: peek reader returned a non-dict document", file=sys.stderr)
            self._send_json(500, {"error": "peek unavailable"})
            return
        # The bound holds at the seam, whichever reader answered, through
        # `peek.normalize_line`, the one row normalizer the fixture
        # reader shares: an explicit `last` keeps the newest lines, the
        # entry-bounded default keeps the newest `MAX_DEFAULT_ROWS` rows
        # (the production reader's entry cap fits inside, so its document
        # still passes through whole), every row carries its record head,
        # each stamp, kind and text is capped, and a bare `unknown` says
        # why in the text. Says rows keep the wider message width through
        # the one peek cap, so a message is never cut mid-word here
        # after surviving the reader whole.
        raw_lines = doc.get("lines") or []
        if limit is None:
            kept = raw_lines[-peek_module.MAX_DEFAULT_ROWS :]
        else:
            kept = raw_lines[-limit:]
        lines = [peek_module.normalize_line(row) for row in kept]
        state = (
            doc.get("state") if doc.get("state") in ("ready", "not-available") else "not-available"
        )
        self._send_json(
            200,
            {
                "peek": {
                    "state": state,
                    "lines": lines,
                    "truncated": bool(doc.get("truncated")) or len(raw_lines) > len(lines),
                }
            },
        )

    def _serve_timeline(self) -> None:
        """One ticket's progress timeline: steps with real times, folded events.

        `?repo=` names the ticket's repo (the short entry name or the
        snapshot's tracker spelling, the tail and peek spelling too)
        and `?number=` the ticket; both are required and the number
        must be a positive integer, the tail route's rule, so the
        caller knows its request is not what it asked. An unknown repo
        answers 404 `unknown repo` and a ticket no source knows
        answers 404 `unknown ticket`, so the caller can tell a bad
        name from a missing ticket; a settings or launch failure
        answers the generic 500 body with the cause on stderr, the
        board route's pattern, never a silent 404. A source outage
        with a local trace degrades the steps to unknown instead of
        failing, while an outage with no local trace at all answers
        the generic 500 body the same way. A cold cache answers from
        local sources with the forge-fed steps `unknown` and `partial`
        true while one background refresh fills the caches.
        """
        query = self._query()
        repo = query.get("repo") or None
        raw_number = query.get("number")
        if repo is None or raw_number is None:
            self._send_json(400, {"error": "timeline needs ?repo= and ?number="})
            return
        try:
            number = int(raw_number)
        except ValueError:
            self._send_json(400, {"error": f"number {raw_number!r} is not an integer"})
            return
        if number < 1:
            self._send_json(400, {"error": f"number {raw_number!r} must be 1 or more"})
            return
        now = self.server_state.clock()
        try:
            bundle = self.server_state.timeline_bundle(repo, number)
        except timeline.RepoUnknown:
            self._send_json(404, {"error": "unknown repo"})
            return
        except timeline.TicketUnknown:
            self._send_json(404, {"error": "unknown ticket"})
            return
        except (launch.LaunchError, settings.SettingsError) as exc:
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "timeline unavailable"})
            return
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "timeline unavailable"})
            return
        try:
            doc = timeline.build_timeline(bundle, now)
        except Exception as exc:  # noqa: BLE001 - a bad bundle reads as unavailable, not a crash
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "timeline unavailable"})
            return
        if not isinstance(doc, dict):
            print("korapy serve: timeline builder returned a non-dict document", file=sys.stderr)
            self._send_json(500, {"error": "timeline unavailable"})
            return
        self._send_json(200, doc)

    def _serve_events(self) -> None:
        query = self._query()
        project = query.get("project") or None
        if project is None:
            self._send_json(400, {"error": "events needs ?project="})
            return
        since, since_problem = _page_float(query.get("resolved_since"), "resolved_since")
        if since_problem is not None:
            self._send_json(400, {"error": since_problem})
            return
        now = self.server_state.clock()
        reader = self.server_state.events_fn or read_project_events
        try:
            rows = reader(project)
        except coord.UsageError:
            self._send_json(400, {"error": f"bad project {project!r}"})
            return
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "events unavailable"})
            return
        shown = []
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            if row.get("resolved_at"):
                if since is None:
                    continue
                at = _resolved_at_epoch(row)
                if at is not None and at < since:
                    continue
            shown.append(_event_row(row))
        self._send_json(
            200,
            {"now": now, "project": project, "events": shown, "resolved_since": since},
        )

    def _serve_journal(self) -> None:
        query = self._query()
        project = query.get("project") or None
        if project is None:
            self._send_json(400, {"error": "journal needs ?project="})
            return
        raw_kind = query.get("kind")
        if raw_kind is None:
            kind = None
        elif not raw_kind.strip():
            self._send_json(400, {"error": f"kind {raw_kind!r} is empty"})
            return
        else:
            kind = raw_kind
        if kind is not None and kind not in coord.KINDS:
            self._send_json(400, {"error": f"kind {kind!r} is unknown"})
            return
        limit, problem = _page_int(query.get("limit"), "limit", JOURNAL_LIMIT_DEFAULT)
        if problem is not None:
            self._send_json(400, {"error": problem})
            return
        limit = min(limit, JOURNAL_LIMIT_MAX)
        raw_cursor = query.get("cursor")
        start = 0
        if raw_cursor is not None:
            try:
                start = int(raw_cursor)
            except (TypeError, ValueError):
                self._send_json(400, {"error": f"cursor {raw_cursor!r} is not an entry index"})
                return
            if start < 0:
                self._send_json(400, {"error": f"cursor {raw_cursor!r} must be 0 or more"})
                return
        now = self.server_state.clock()
        reader = self.server_state.journal_fn or read_project_journal
        try:
            entries = reader(project)
        except coord.UsageError:
            self._send_json(400, {"error": f"bad project {project!r}"})
            return
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "journal unavailable"})
            return
        kept = [
            entry
            for entry in entries or ()
            if isinstance(entry, dict) and (kind is None or entry.get("kind") == kind)
        ]
        total = len(kept)
        pos = min(start, total)
        page = kept[pos : pos + limit]
        self._send_json(
            200,
            {
                "now": now,
                "project": project,
                "entries": page,
                "cursor": str(pos + len(page)),
                "total": total,
                "limit": limit,
            },
        )

    def _serve_activity(self) -> None:
        """The merged feed: every project's journal and resolved events, newest first.

        `?since=` keeps entries at or after that epoch (timeless rows
        survive, the served-filter rule); `?limit=` pages newest first
        with the board route's bounds. `shipped` lists merged tickets
        with merge time and review rounds from local records only,
        newest first, capped to the same limit. In fixture mode the
        route answers the fixture file's `activity` entry instead of
        the live host.
        """
        query = self._query()
        since, since_problem = _page_float(query.get("since"), "since")
        if since_problem is not None:
            self._send_json(400, {"error": since_problem})
            return
        limit, problem = _page_int(query.get("limit"), "limit", ACTIVITY_LIMIT_DEFAULT)
        if problem is not None:
            self._send_json(400, {"error": problem})
            return
        limit = min(limit, ACTIVITY_LIMIT_MAX)
        now = self.server_state.clock()
        fixture = self.server_state.activity_fixture
        if fixture is not None:
            try:
                raw_entries = list(fixture.get("entries") or [])
                raw_shipped = list(fixture.get("shipped") or [])
            except Exception as exc:  # noqa: BLE001 - a request never drops the connection
                print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
                self._send_json(500, {"error": "activity unavailable"})
                return
            rows = [row for row in raw_entries if _activity_kept(row, since)]
            merged = sorted(rows, key=_activity_sort_key)
            shipped = _sort_shipped(raw_shipped)[:limit]
            self._send_json(
                200,
                {
                    "now": now,
                    "entries": merged[:limit],
                    "total": len(merged),
                    "limit": limit,
                    "since": since,
                    "shipped": shipped,
                },
            )
            return
        projects_reader = self.server_state.projects_fn or projects.load_all
        journal_reader = self.server_state.journal_fn or read_project_journal
        events_reader = self.server_state.events_fn or read_project_events
        shipped_reader = self.server_state.shipped_fn or read_shipped
        try:
            found = projects_reader()
            journals: dict[str, list] = {}
            events: dict[str, list] = {}
            for project in found or ():
                name = getattr(project, "name", None)
                if not isinstance(name, str) or not name:
                    name = str(project)
                journals[name] = journal_reader(name)
                events[name] = events_reader(name)
            shipped_rows = shipped_reader()
        except Exception as exc:  # noqa: BLE001 - a request never drops the connection
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "activity unavailable"})
            return
        merged = merge_activity(journals, events, since)
        shipped = _sort_shipped(shipped_rows)[:limit]
        self._send_json(
            200,
            {
                "now": now,
                "entries": merged[:limit],
                "total": len(merged),
                "limit": limit,
                "since": since,
                "shipped": shipped,
            },
        )

    def _serve_stream(self) -> None:
        state = self.server_state
        query = self._query()
        raw_topics = query.get("topics")
        if raw_topics is None:
            topics = list(STREAM_TOPICS)
        else:
            if not raw_topics.strip():
                self._send_json(400, {"error": f"topics {raw_topics!r} is empty"})
                return
            topics = [part.strip() for part in raw_topics.split(",") if part.strip()]
            if not topics:
                self._send_json(400, {"error": f"topics {raw_topics!r} is empty"})
                return
            unknown = [part for part in topics if part not in STREAM_TOPICS]
            if unknown:
                self._send_json(400, {"error": f"unknown stream topic {unknown[0]!r}"})
                return
        project = query.get("project") or None
        if project is None and {"events", "journal"} & set(topics):
            self._send_json(400, {"error": "stream topics events and journal need ?project="})
            return
        raw_cursor = query.get("cursor")
        if raw_cursor is not None and _parse_stream_cursor(raw_cursor) == (None, None, None):
            self._send_json(400, {"error": f"cursor {raw_cursor!r} is not a stream cursor"})
            return
        with state.lock:
            if state.live_streams >= state.max_streams:
                shed = True
            else:
                state.live_streams += 1
                shed = False
        if shed:
            body = json.dumps({"error": "too many streams"}).encode("utf-8")
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", webui.NO_SNIFF)
            self.send_header("Retry-After", str(STREAM_RETRY_AFTER_S))
            echo = self._echo_origin()
            if echo is not None:
                self.send_header("Access-Control-Allow-Origin", echo)
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            self._run_stream(topics, project, raw_cursor)
        finally:
            with state.lock:
                state.live_streams -= 1

    def _emit_stream(self, event: str, sid: str, data) -> None:
        """One SSE frame: id, event, JSON data, flushed at once."""
        body = json.dumps(data).encode("utf-8")
        self.wfile.write(f"id: {sid}\nevent: {event}\n".encode("utf-8"))
        for line in body.split(b"\n"):
            self.wfile.write(b"data: " + line + b"\n")
        self.wfile.write(b"\n")
        self.wfile.flush()

    def _client_gone(self) -> bool:
        """Whether the stream's client went away: readable means EOF here.

        A GET carries no body on a close-delimited (HTTP/1.0)
        connection, so any readable byte is the client's FIN, not a
        request. The peek leaves a pipelined byte in place instead of
        eating it. Lets a closed stream release its slot without
        waiting for the next heartbeat write.
        """
        try:
            ready, _, _ = select.select([self.connection], [], [], 0)
        except (OSError, ValueError):
            return True
        if not ready:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _run_stream(self, topics: list, project: str | None, param_cursor: str | None) -> None:
        state = self.server_state
        # Resume: the reconnect header wins. EventSource re-requests the
        # frozen URL on every reconnect, so only the header moves; a
        # stray header restarts the log at its end, while a bad
        # `?cursor=` already failed fast above.
        resume = self.headers.get("Last-Event-ID") or param_cursor
        _, _, journal_wanted = _parse_stream_cursor(resume)
        if project is None:
            if {"events", "journal"} & set(topics):
                raise AssertionError("unreachable: _serve_stream answers 400 without one")
            # A snapshot-only stream reads no project: "" never reaches a reader.
            project = ""
        events_fn = state.events_fn or read_project_events
        journal_fn = state.journal_fn or read_project_journal
        if "snapshot" in topics:
            # The served digest, never a fresh build: a snapshot poll
            # every 0.2 s must not rebuild a 6 s snapshot each time.
            doc, _, _, _, _ = state._serve_doc()
            if not isinstance(doc, dict):
                self._send_json(500, {"error": "stream unavailable"})
                return
            snap_digest = _digest(doc)
        else:
            snap_digest = None
        try:
            unresolved = (
                [
                    _event_row(row)
                    for row in events_fn(project)
                    if isinstance(row, dict) and not row.get("resolved_at")
                ]
                if "events" in topics
                else None
            )
            entries = (
                [entry for entry in journal_fn(project) if isinstance(entry, dict)]
                if "journal" in topics
                else []
            )
        except coord.UsageError:
            self._send_json(400, {"error": f"bad project {project!r}"})
            return
        except Exception as exc:  # noqa: BLE001 - a stillborn stream answers 500, not silence
            print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
            self._send_json(500, {"error": "stream unavailable"})
            return
        if journal_wanted is None:
            journal_pos = len(entries)
        else:
            journal_pos = min(journal_wanted, len(entries))

        def _sid(topic: str, pos: str) -> str:
            # Full-state frames in a journal-bearing stream carry the
            # journal cursor up front, so a reconnect from any frame
            # resumes the log: journal frames keep their plain index id.
            if topic != "journal" and "journal" in topics:
                return f"{journal_pos}:{topic}:{pos}"
            return f"{topic}:{pos}"

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", webui.NO_SNIFF)
        self.send_header("Connection", "close")
        echo = self._echo_origin()
        if echo is not None:
            self.send_header("Access-Control-Allow-Origin", echo)
        self.end_headers()
        try:
            if snap_digest is not None:
                self._emit_stream(
                    "snapshot", _sid("snapshot", snap_digest), {"digest": snap_digest}
                )
            last_events = None
            if unresolved is not None:
                last_events = _digest(unresolved)
                self._emit_stream(
                    "events",
                    _sid("events", last_events),
                    {"project": project, "events": unresolved},
                )
            if "journal" in topics and journal_pos < len(entries):
                backlog = entries[journal_pos:]
                journal_pos = len(entries)
                self._emit_stream(
                    "journal",
                    f"journal:{journal_pos}",
                    {"project": project, "entries": backlog, "cursor": str(journal_pos)},
                )
            last_beat = state.clock()
            while True:
                if self._client_gone():
                    return
                time.sleep(state.stream_poll_s)
                if self._client_gone():
                    return
                idle = True
                if snap_digest is not None:
                    doc, _, _, _, _ = state._serve_doc()
                    if isinstance(doc, dict):
                        digest = _digest(doc)
                        if digest != snap_digest:
                            snap_digest = digest
                            self._emit_stream(
                                "snapshot", _sid("snapshot", digest), {"digest": digest}
                            )
                            idle = False
                if unresolved is not None:
                    try:
                        rows = events_fn(project)
                    except coord.UsageError:
                        # The project went away mid-stream: close it instead
                        # of idling on stale data.
                        return
                    except Exception as exc:  # noqa: BLE001 - a failed poll heals on the next one
                        print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
                    else:
                        current = [
                            _event_row(row)
                            for row in rows or ()
                            if isinstance(row, dict) and not row.get("resolved_at")
                        ]
                        digest = _digest(current)
                        if digest != last_events:
                            last_events = digest
                            self._emit_stream(
                                "events",
                                _sid("events", digest),
                                {"project": project, "events": current},
                            )
                            idle = False
                if "journal" in topics:
                    try:
                        entries = [
                            entry for entry in journal_fn(project) if isinstance(entry, dict)
                        ]
                    except coord.UsageError:
                        # The project went away mid-stream: close it instead
                        # of idling on stale data.
                        return
                    except Exception as exc:  # noqa: BLE001 - a failed poll heals on the next one
                        print(f"korapy serve: {snapshot.error_text(exc)}", file=sys.stderr)
                    else:
                        if len(entries) < journal_pos:
                            # The log shrank under the cursor (old
                            # archives pruned): fast-forward to the end,
                            # the same rule polling uses past the end.
                            journal_pos = len(entries)
                        if len(entries) > journal_pos:
                            fresh = entries[journal_pos:]
                            journal_pos = len(entries)
                            self._emit_stream(
                                "journal",
                                f"journal:{journal_pos}",
                                {
                                    "project": project,
                                    "entries": fresh,
                                    "cursor": str(journal_pos),
                                },
                            )
                            idle = False
                if idle and state.clock() - last_beat >= state.stream_heartbeat_s:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    last_beat = state.clock()
        except (OSError, ValueError):
            # The client went away mid-write: the slot releases below.
            return

    def do_GET(self) -> None:
        self._count()
        if self._denied_host():
            return
        if webui.is_ui_path(urlsplit(self.path).path):
            self._serve_ui()
            return
        if not self._authorized():
            return
        path = urlsplit(self.path).path
        if path == "/v1/snapshot":
            self._serve_snapshot()
        elif path == "/v1/agents":
            self._serve_agents()
        elif path == "/v1/quota":
            self._serve_section("quota")
        elif path == "/v1/capacity":
            self._serve_section("capacity")
        elif path == "/v1/disks":
            self._serve_section("disk")
        elif path == "/v1/board":
            self._serve_board()
        elif path == "/v1/projects":
            self._serve_projects()
        elif path == "/v1/tail":
            self._serve_tail()
        elif path == "/v1/peek":
            self._serve_peek()
        elif path == "/v1/timeline":
            self._serve_timeline()
        elif path == "/v1/events":
            self._serve_events()
        elif path == "/v1/journal":
            self._serve_journal()
        elif path == "/v1/activity":
            self._serve_activity()
        elif path == "/v1/stream":
            self._serve_stream()
        elif path == "/v1/version":
            self._send_json(200, {"api": API_VERSION, "schema_version": snapshot.SCHEMA_VERSION})
        elif path == "/v1/health":
            self._serve_health()
        else:
            self._send_json(404, {"error": "not found"})

    def do_OPTIONS(self) -> None:
        self._count()
        if self._denied_host():
            return
        if webui.is_ui_path(urlsplit(self.path).path):
            self._send_json(405, {"error": f"method {self.command} not allowed"})
            return
        origin = self.headers.get("Origin")
        wanted = self.headers.get("Access-Control-Request-Method")
        if origin is not None and wanted is not None and self._echo_origin() is not None:
            self._send_empty(
                204,
                (
                    ("Access-Control-Allow-Origin", origin),
                    ("Access-Control-Allow-Methods", "GET"),
                    ("Access-Control-Allow-Headers", "Authorization"),
                ),
            )
            return
        if not self._authorized():
            return
        self._send_json(405, {"error": f"method {self.command} not allowed"})

    def _method_not_allowed(self) -> None:
        self._count()
        if self._denied_host():
            return
        if webui.is_ui_path(urlsplit(self.path).path):
            self._send_json(405, {"error": f"method {self.command} not allowed"})
            return
        if not self._authorized():
            return
        self._send_json(405, {"error": f"method {self.command} not allowed"})

    do_POST = _method_not_allowed
    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_HEAD = _method_not_allowed

    def __getattr__(self, name: str):
        # Any other `do_*` method answers 405: v1 registers GET only.
        # Scoped to `do_` so only method handlers resolve this way.
        if name.startswith("do_"):
            return self._method_not_allowed
        raise AttributeError(name)


class _Server(ThreadingHTTPServer):
    """An HTTP server carrying its `_State`: the served snapshot cache.

    The one server type `make_server` returns, so the background loop
    (`state.start_background`) and the tests driving `rebuild` read a
    typed attribute instead of a per-instance stamp. The bind family
    still varies per server through the small bound subclass below.
    """

    state: _State


def make_server(
    # `object`: junk builders answer 500 (tested); see `_State`.
    build: Callable[[], object] | None = None,
    port: int = 0,
    clock: Callable[[], float] | None = None,
    quiet: bool = False,
    bind: str = "127.0.0.1",
    allowed_origins: tuple[str, ...] = (),
    token_required: bool = False,
    token_reader: Callable[[], str | None] | None = None,
    board_open: Callable[[], board.Store] | None = None,
    projects_fn: Callable[[], list] | None = None,
    tail_fn: Callable[[str, int, int], str] | None = None,
    tail_max: int = TAIL_MAX_DEFAULT,
    peek_fn: Callable[[str, int, "int | None", "str | None"], object] | None = None,
    events_fn: Callable[[str], list] | None = None,
    journal_fn: Callable[[str], list] | None = None,
    shipped_fn: Callable[[], list] | None = None,
    timeline_fn: Callable[[str, int], dict] | None = None,
    activity_fixture: dict | None = None,
    max_streams: int = MAX_STREAMS_DEFAULT,
    stream_poll_s: float = STREAM_POLL_S,
    stream_heartbeat_s: float = STREAM_HEARTBEAT_S,
    snapshot_ttl_s: float = SNAPSHOT_TTL_S_DEFAULT,
    web_files: dict[str, bytes] | None = None,
) -> _Server:
    """An HTTP server answering the v1 routes.

    `build` returns the snapshot document (`collect` by default, the
    same readers the `snapshot` verb uses). Health reports the host the
    built document names. `bind` defaults to loopback and `port` 0
    binds an ephemeral one (the `serve.port` setting defaults to the
    fixed `SERVE_PORT_DEFAULT` instead); the bound address reads as
    `server.server_address`.
    `bind` names the listening address. When no token is required (a
    loopback bind) every request must carry a loopback Host
    (`127.0.0.1`, `localhost`, or `::1`, with any port); any other,
    missing, or malformed Host answers 421 before routing or auth, on
    the dashboard shell too, so a rebinding page never reaches a data
    route. Remote binds keep their token rule unchanged. `board_open`
    opens the board store per
    board request (`board.open_store`
    by default); `projects_fn` lists the registered projects
    (`projects.load_all` by default); `tail_fn` renders tail output
    (`read_tail` by default),
    capped at `tail_max` lines; `peek_fn` reads one ticket's peek
    document (`read_peek` by default), bounded at the seam to the
    peek row cap;
    `events_fn` reads one project's event
    rows (`read_project_events` by default); `journal_fn` reads one
    project's logbook (`read_project_journal` by default); `shipped_fn`
    lists merged tickets with rounds (`read_shipped` by default);
    `timeline_fn` assembles one ticket's timeline bundle (the live
    readers by default, sharing the server's timeline caches);
    `activity_fixture` answers `/v1/activity` from a fixture file
    (`fixture_activity` by default in fixture mode) instead of the live
    host. Past
    `max_streams` concurrent streams the next is shed with a 503; the
    stream polls the stores every `stream_poll_s` and heartbeats every
    `stream_heartbeat_s`. The snapshot builds in the background every
    `snapshot_ttl_s` seconds once `state.start_background` runs
    (`cmd_serve` starts it; tests drive `rebuild` directly), and
    requests always serve the last good build instantly: each rebuild
    bumps a generation counter served as the `ETag`, with the build
    age as `Age`. `server.state` exposes the `_State` for introspection
    (tests watch `live_streams` and drive `rebuild`). `web_files`
    injects raw dashboard bytes; without it the packaged files load once,
    and a load failure degrades the UI routes instead of refusing startup.
    The caller enforces the bind rules; `token_required` with a
    `token_reader` enforces the bearer token per request.
    """
    if web_files is None:
        try:
            web_assets = webui.load_assets()
        except Exception as exc:  # noqa: BLE001 - a broken table degrades the UI, never startup
            print(f"korapy serve: dashboard assets unavailable: {exc}", file=sys.stderr)
            web_assets = {}
    else:
        web_assets = webui.build_assets(web_files)
    state = _State(
        build=build if build is not None else collect,
        clock=clock if clock is not None else time.time,
        quiet=quiet,
        allowed_origins=allowed_origins,
        token_required=token_required,
        token_reader=token_reader,
        board_open=board_open,
        projects_fn=projects_fn,
        tail_fn=tail_fn,
        tail_max=tail_max,
        peek_fn=peek_fn,
        events_fn=events_fn,
        journal_fn=journal_fn,
        shipped_fn=shipped_fn,
        timeline_fn=timeline_fn,
        activity_fixture=activity_fixture,
        max_streams=max_streams,
        stream_poll_s=stream_poll_s,
        stream_heartbeat_s=stream_heartbeat_s,
        snapshot_ttl_s=snapshot_ttl_s,
        web_assets=web_assets,
    )

    class _BoundHandler(_Handler):
        server_state = state

    class _BoundServer(_Server):
        address_family = server_family(bind)

    server = _BoundServer((bind, port), _BoundHandler)
    server.daemon_threads = True
    server.state = state
    return server


def collect() -> dict:
    """Build the snapshot document from the host's local readers.

    The production builder: the shared `snapshot.collect_kwargs`
    helper, so the API and the CLI can never disagree. Reads files
    only: no `gh`, no network, no service control.
    """
    return snapshot.build(**snapshot.collect_kwargs())


def _read_fixture_object(path: str) -> dict:
    """The JSON object in fixture file `path`, or a `ServeError`.

    The one fail-closed fixture read: a missing, corrupt, or
    non-object file raises, so a bad fixture refuses startup (exit 4)
    instead of serving half a page. Every fixture consumer
    (`fixture_build`, `fixture_peek`, `fixture_activity`) reads
    through here, so the three agree on what a bad file means.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except OSError as exc:
        raise ServeError(f"cannot read snapshot fixture {path}: {exc}") from exc
    except ValueError as exc:
        raise ServeError(f"snapshot fixture {path} is not JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ServeError(f"snapshot fixture {path} is not a JSON object")
    return doc


def fixture_build(path: str) -> Callable[[], dict]:
    """A snapshot builder reading a saved document from `path`.

    Fixture mode: the snapshot-derived routes answer the file instead
    of the live host, so the page can be developed, tested and
    screenshotted without a running fleet. The peek route answers the
    file's `peek` entry through `fixture_peek` and its `activity`
    entry through `fixture_activity` as well; board, tail, events and
    journal still read the live host. The file loads once here through
    `_read_fixture_object`, the one fail-closed fixture read, never
    per request.
    """
    doc = _read_fixture_object(path)
    return lambda: doc


def fixture_peek(path: str) -> Callable[[str, int, "int | None", "str | None"], dict]:
    """A peek reader answering a fixture file's `peek` entry.

    Keys are `"<repo>#<number>"`; an unlisted ticket reads
    `not-available`, like a live ticket with no session, so the page
    shows the same miss offline. A fixture without a `peek` object
    answers every ticket that way. Rows normalize through
    `peek.normalize_line`, the one row normalizer the live handler
    shares, so fixture records fold, cap and diagnose exactly like
    live ones. The file loads once here (the same fail-closed read
    as `fixture_build`), never per request.
    """
    from korapy import peek as peek_module

    doc = _read_fixture_object(path)
    table = doc.get("peek")
    if not isinstance(table, dict):
        table = {}

    def reader(repo: str, number: int, last: int | None, role: str | None = None) -> dict:
        found = table.get(f"{repo}#{number}")
        if not isinstance(found, dict) or not isinstance(found.get("lines"), list):
            return peek_module._not_available()
        lines = [peek_module.normalize_line(row) for row in found["lines"]]
        if last is None:
            kept = lines
        elif last:
            kept = lines[-last:]
        else:
            kept = []
        return {
            "state": found.get("state")
            if found.get("state") in ("ready", "not-available")
            else "ready",
            "lines": kept,
            "truncated": bool(found.get("truncated")) or len(kept) < len(lines),
        }

    return reader


#: The user unit that keeps the dashboard API running. One fact, one
#: place: the install step writes this exact file name, and the guide
#: names the same unit.
SERVE_UNIT_NAME = "korapy-serve.service"

#: Seconds the manager waits before restarting the API after it exits:
#: short, so a crash loops back quickly without hot-spinning.
SERVE_RESTART_SEC = 5


def serve_unit_path(env=None) -> str:
    """The API unit path the install step writes. Pure.

    The directory is the drive timer's systemd user dir: one resolver
    for the dir, a different file name for the unit.
    """
    return os.path.join(drivestate.timer_dir(env), SERVE_UNIT_NAME)


def serve_unit_text(bind, port, korapy_bin=None) -> str:
    """The shipped API unit: run `korapy serve` on loopback, then restart. Pure.

    `bind` and `port` are baked from the `serve.bind` and `serve.port`
    settings at install time, so a new bind or port needs a reinstall,
    which overwrites hand edits, exactly like the drive timer's gap.
    `korapy_bin` is the binary the unit starts; None resolves the
    shipped `make install` location from `drivestate`, the one home
    of the binary fact the drive and heartbeat units share, so the
    three can never disagree. The unit carries the unit binary's
    directory first on PATH, rendered through the shared
    `drivestate.unit_path_line` like the drive unit, so no unit
    hard-codes its own copy. The text uses only `%h`-style
    specifiers: never a home path, a user name or a host. A
    non-loopback bind or a bad port raises `ServeError` (exit 4): the
    seam fails closed no matter which caller passes it, the same
    refusal `serve` itself applies, plus one the unit adds: port 0
    stays legal for a throwaway `serve` run but never for the unit,
    whose `Restart=always` would rebake a new ephemeral port on every
    crash, so install names a fixed port or refuses.
    """
    if korapy_bin is None:
        korapy_bin = drivestate.TIMER_KORAPY_BIN
    problem = check_bind(bind, port, allow_remote=False, has_token=False)
    if problem is None and port == 0:
        problem = (
            "serve port 0 needs a fixed port for install-unit (ephemeral ports move on restart)"
        )
    if problem is not None:
        raise ServeError(problem)
    return (
        "[Unit]\n"
        "Description=korapy dashboard API (read-only, loopback)\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={korapy_bin} serve --bind {bind} --port {port}\n"
        "Restart=always\n"
        f"RestartSec={SERVE_RESTART_SEC}\n"
        f"{drivestate.unit_path_line(korapy_bin)}"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _serve_systemctl(args, run):
    """Run one `systemctl --user` step of the install: raise on failure.

    A dead bus or a missing binary raises `units.Unreachable` (exit 3);
    any other failure raises `ServeError` (exit 4) naming the step. The
    API install owns this seam, exactly like the drive install owns its
    own: no module but `serve` itself reaches a private `serve._` name.
    A seam raise reads as unreachable through `units.run_step`, the
    shared mapping the drive install reaches too: the production seam
    `units.default_run`
    already converts its own failures into a `returncode` 127 result,
    which reads as unreachable below, and a future seam raising
    `TimeoutExpired` must not escape as a traceback. This module never
    names `subprocess` itself (the server's import closure forbids it);
    it reaches the shared mapping instead.
    """
    argv = ["systemctl", "--user", *args]
    proc = units.run_step(run, argv, drivestate.TIMER_TIMEOUT_S)
    if proc.returncode == 127:
        detail = (proc.stderr or "").strip() or "systemctl not found (exit 127)"
        raise units.Unreachable(f"cannot run {cmdtext.render(argv)}: {detail}")
    if proc.returncode != 0:
        tail = ((proc.stderr or "").strip().splitlines() or ["failed"])[-1]
        if "failed to connect to bus" in tail.lower() or "no medium found" in tail.lower():
            raise units.Unreachable(f"cannot run {cmdtext.render(argv)}: {tail}")
        raise ServeError(f"cannot run {cmdtext.render(argv)}: {tail}")


def install_serve_unit(*, env=None, run=units.default_run, korapy_bin=None, bind, port) -> tuple:
    """Install and enable the API user unit: the one explicit operator step.

    Writes the unit, reloads the manager, then `enable --now` the unit
    so the API serves past a reboot or a stop. Returns the (path,
    changed) pair: a second run over identical text reports unchanged
    (changed False) and skips the reload while still ensuring the unit
    is enabled and started. A reinstall after a settings change
    rewrites the unit, overwriting hand edits. Only this function
    writes or enables the API unit: the server never calls it, and the
    CLI reaches it only through `korapy serve install-unit`. `bind`
    and `port` come from the `serve.bind` and `serve.port` settings,
    resolved by the caller through the one settings resolver; a
    refused bind or port raises `ServeError` before anything is
    written. The unit dir is created through `paths.ensure_dir`, so it
    stays owner-only whatever the umask is.
    """
    text = serve_unit_text(bind, port, korapy_bin)
    directory = drivestate.timer_dir(env)
    try:
        from korapy import paths as paths_mod

        paths_mod.ensure_dir(directory)
    except OSError as err:
        raise ServeError(f"cannot create {directory}: {err}") from None
    path = serve_unit_path(env)
    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == text:
                _serve_systemctl(["enable", "--now", SERVE_UNIT_NAME], run)
                return path, False
    except FileNotFoundError:
        pass
    except OSError as err:
        raise ServeError(f"cannot read the API unit {path}: {err}") from None
    try:
        from korapy import paths as paths_mod

        paths_mod.atomic_write_text(path, text)
    except OSError as err:
        raise ServeError(f"cannot write the API unit: {err}") from None
    _serve_systemctl(["daemon-reload"], run)
    _serve_systemctl(["enable", "--now", SERVE_UNIT_NAME], run)
    return path, True


def uninstall_serve_unit(*, run, env=None) -> bool:
    """Remove the API user unit: stop, disable, delete, reload. Destructive.

    `run` is the manager seam and is required: there is no default,
    so a caller that passes nothing fails closed instead of reaching
    the real manager. Returns True when a unit was removed, False when
    none was installed (no seam call then: nothing to do), and False
    too when the file is already gone at removal, or vanishes
    before the disable step finishes: a concurrent uninstall winning
    the race reads as not installed, not as a removal failure. A dead
    bus or a missing binary raises `units.Unreachable` (exit 3); any
    other failure raises `ServeError` (exit 4) naming the step.
    """
    path = serve_unit_path(env)
    if not os.path.exists(path):
        return False
    try:
        _serve_systemctl(["disable", "--now", SERVE_UNIT_NAME], run)
    except (ServeError, units.Unreachable):
        if not os.path.exists(path):
            return False
        raise
    try:
        os.unlink(path)
    except FileNotFoundError:
        return False
    except OSError as err:
        raise ServeError(f"cannot remove the API unit {path}: {err}") from None
    _serve_systemctl(["daemon-reload"], run)
    return True


def cmd_install_serve_unit(args: argparse.Namespace) -> int:
    """Install (or remove, with `--uninstall`) the API user unit.

    The only path that writes or removes the API unit. The server never
    reaches it: the `serve` verb calls it only for `install-unit`. The
    bind and port come from the `serve.bind` and `serve.port` settings,
    resolved here: a reinstall picks up a changed bind or port.
    """
    if args.uninstall:
        try:
            removed = uninstall_serve_unit(run=units.default_run)
        except units.Unreachable as problem:
            _err(str(problem))
            return UNREACHABLE
        except ServeError as problem:
            _err(str(problem))
            return USAGE
        if not removed:
            _err(f"{SERVE_UNIT_NAME} is not installed")
            return NOTHING
        path = serve_unit_path()
        sys.stdout.write(f"removed {path}\ndisabled {SERVE_UNIT_NAME}\n")
        return OK
    from korapy import paths

    try:
        resolved = settings.load()
    except (settings.SettingsError, paths.PathError) as problem:
        _err(str(problem))
        return USAGE
    try:
        path, changed = install_serve_unit(bind=resolved["serve.bind"], port=resolved["serve.port"])
    except units.Unreachable as problem:
        _err(str(problem))
        return UNREACHABLE
    except ServeError as problem:
        _err(str(problem))
        return USAGE
    if changed:
        sys.stdout.write(f"installed {path}\nenabled {SERVE_UNIT_NAME}\n")
    else:
        sys.stdout.write(f"unchanged {path}\nenabled {SERVE_UNIT_NAME}\n")
    return OK


def cmd_serve(args: argparse.Namespace) -> int:
    """Run the `serve` verb."""
    from korapy import paths

    try:
        resolved = settings.load()
    except (settings.SettingsError, paths.PathError) as err:
        _err(str(err))
        return USAGE
    try:
        token_path = paths.api_token_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    bind = args.bind or resolved["serve.bind"]
    port = args.port if args.port is not None else resolved["serve.port"]
    origins = list(resolved["serve.origins"]) + list(args.allow_origin or ())
    remote = not is_loopback(bind)
    if args.new_token:
        try:
            mint_token(token_path)
        except ServeError as err:
            _err(str(err))
            return USAGE
    try:
        have_token = read_token(token_path) is not None
    except ServeError as err:
        _err(str(err))
        return USAGE
    problem = check_origins(origins)
    if problem is None:
        problem = check_bind(bind, port, allow_remote=args.allow_remote, has_token=have_token)
    if problem is not None:
        _err(problem)
        return USAGE
    warning = token_file_warning(token_path)
    if warning is not None:
        _err(warning)
        if remote:
            return USAGE
    try:
        state_dir = paths.state_dir()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        os.listdir(state_dir)
    except OSError as err:
        _err(f"cannot read state dir {state_dir}: {err}")
        return UNREACHABLE
    peek_reader = None
    activity_fixture = None
    if args.snapshot_file is not None:
        try:
            build = fixture_build(args.snapshot_file)
            peek_reader = fixture_peek(args.snapshot_file)
            activity_fixture = fixture_activity(args.snapshot_file)
        except ServeError as err:
            _err(str(err))
            return USAGE
    else:
        build = collect
    try:
        server = make_server(
            build=build,
            bind=bind,
            port=port,
            allowed_origins=tuple(origins),
            token_required=remote,
            token_reader=lambda: read_token(token_path),
            peek_fn=peek_reader,
            activity_fixture=activity_fixture,
            tail_max=resolved["serve.tail_max"],
            max_streams=resolved["serve.max_streams"],
            snapshot_ttl_s=resolved["serve.snapshot_ttl_s"],
        )
    except OSError as err:
        if err.errno == errno.EADDRINUSE:
            _err(
                f"serve bind {bind}:{port} is already in use; "
                "use --port N for another port or --port 0 for a free one"
            )
            return RACE
        _err(f"cannot bind serve to {bind}:{port}: {err.strerror or err}")
        return USAGE
    host, bound, *_ = server.server_address
    for line in startup_lines(host, bound, token_required=remote, token_path=token_path):
        print(line)

    def _stop(signum: int, frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    # The snapshot builds in the background from here: the first
    # build lands behind serving, so early requests answer 503
    # warming while later ones serve the last good build instantly.
    server.state.start_background()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.state.stop_background()
        server.server_close()
    return OK


def add_parser(sub) -> None:
    """Register `serve` on the top-level subparsers."""
    p = sub.add_parser(
        "serve",
        help="run the read-only dashboard API on loopback (a wider bind needs --allow-remote and a token)",
    )
    p.add_argument("--bind", default=None, help="address to bind (default serve.bind, 127.0.0.1)")
    p.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            f"port to bind (default serve.port, {SERVE_PORT_DEFAULT}; "
            "0 picks a free port for a second or throwaway instance)"
        ),
    )
    p.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback bind (needs a token file)",
    )
    p.add_argument(
        "--allow-origin",
        action="append",
        default=None,
        help="dashboard origin allowed cross-origin (repeatable, exact match, no wildcards)",
    )
    p.add_argument(
        "--new-token",
        action="store_true",
        help="mint the API token file, then serve",
    )
    p.add_argument(
        "--snapshot-file",
        default=None,
        metavar="PATH",
        help="serve a saved snapshot document instead of the live host (screenshot and dev use)",
    )
    verbs = p.add_subparsers(dest="serve_verb", required=False)
    install = verbs.add_parser(
        "install-unit",
        help="install and enable the user unit that keeps the dashboard API running",
    )
    install.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the unit, stop it and reload the manager",
    )
    install.set_defaults(func=cmd_install_serve_unit)
    p.set_defaults(func=cmd_serve)
