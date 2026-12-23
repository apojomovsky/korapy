"""The UI review step on `tui`-scoped tickets.

A ticket whose title scope is `(tui)` waits after its code review
for a UI review: the coordinator renders the TUI against a snapshot
carrying the case under review, then records the pass with
`korapy review ui-record` for the exact head. The record is one
`.ok` file per ticket and head under the state dir (see `paths`),
replacing the hand-made file the pipeline used to wait on; a head
that is not the ticket's current head is refused, so the file always
belongs to one head. A ticket whose latest approving review head
has no record lists in snapshot attention with that head.

Pure cores, thin seams: the scope rule, the waiting derivation and
the approval join are pure over plain data; the record files go
through `paths` and the session scans through `reviewrecord`, so
tests inject plain rows and temp dirs, never the host state.
"""

import json
import os
import re
import tempfile
import time

from korapy import paths, reviewrecord

#: The title scope that requires a UI review: one scope, lowercase,
#: compared case-insensitively after stripping, so `feat(TUI):`
#: still counts and `feat tui:` (no parentheses) never does.
SCOPE = "tui"

#: The record files' own schema, beside any report schema: a bump
#: here changes only these files.
SCHEMA_VERSION = 1

#: The record file suffix: one `.ok` file per ticket and head, named
#: for both, so the pipeline's exact-head check stays a file
#: existence read.
RECORD_SUFFIX = ".ok"

#: A conventional title with a parenthesized scope list: a type
#: word, one `(scope, ...)` group, an optional breaking `!`, then
#: the colon. The type itself is unchecked (any letter word opens
#: the rule); only the parenthesized group decides, so a title
#: spelling the scope without parentheses never matches.
_SCOPE_RE = re.compile(r"^[A-Za-z]+\(([^)]*)\)!?\s*:")

#: A record head: a full commit SHA, hex either case, stored
#: lowercase. Short ids never name a file: two heads sharing a
#: prefix would collide on one record.
_HEAD_RE = re.compile(r"[0-9a-fA-F]{40}\Z")


def title_scopes(title):
    """The title's conventional scopes, lowercase, in order. Pure.

    The parenthesized group after the type word splits on commas
    (`fix(tui,docs):` reads `("tui", "docs")`); a title with no
    parenthesized scope, or no usable title at all, reads empty, so
    only the `(scope)` spelling ever requires a review.
    """
    if not isinstance(title, str):
        return ()
    match = _SCOPE_RE.match(title.strip())
    if match is None:
        return ()
    return tuple(part.strip().lower() for part in match.group(1).split(",") if part.strip())


def requires_ui_review(title) -> bool:
    """Whether a ticket title requires a UI review. Pure.

    True when `tui` is one of the title's parenthesized scopes.
    """
    return SCOPE in title_scopes(title)


def _check_head(head):
    """The normalized full head SHA, or raises ValueError."""
    text = str(head or "").strip().lower()
    if not _HEAD_RE.match(text):
        raise ValueError(f"ui review needs a full commit sha, got {head!r}")
    return text


def _check_number(number):
    """The ticket number, or raises ValueError."""
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError(f"ui review ticket number {number!r} must be a positive integer")
    return int(number)


def _check_ticket(repo, number):
    """The `(repo, number)` pair in session spelling, or raises ValueError."""
    if not paths.plain_repo_name(repo):
        raise ValueError(f"ui review repo {repo!r} is not a plain repository name")
    return str(repo), _check_number(number)


def _check_tracker_repo(repo):
    """The tracker repo spelling a snapshot row carries, or raises ValueError.

    Snapshot rows key tickets by the tracker repo (`owner/name`),
    which is not a plain session-dir name, so only blank and
    whitespace-carrying spellings refuse here.
    """
    text = str(repo or "").strip()
    if not text or any(part.isspace() for part in text):
        raise ValueError(f"ui review tracker repo {repo!r} is not usable")
    return text


def record_dir(env=None):
    """The UI review record dir: `<state>/ui-reviews`, resolved here only.

    The one resolver for the record root: the verb and every reader
    build under it, so no second copy of the location exists. Like
    every state path, the base follows `paths.state_dir`.
    """
    env = os.environ if env is None else env
    return os.path.join(paths.state_dir(env), "ui-reviews")


def record_path(repo, number, head, env=None):
    """The record file for one ticket and head, resolved here only.

    Named for the ticket and the exact head
    (`<repo>-<number>-<head>.ok`), so the pipeline's check stays a
    file existence read and a stale head never matches a newer
    record. A repo name that could leave the dir, a bad number, or
    a short head raises ValueError naming it.
    """
    repo, number = _check_ticket(repo, number)
    head = _check_head(head)
    return os.path.join(record_dir(env), f"{repo}-{number}-{head}{RECORD_SUFFIX}")


def write_record(repo, number, head, env=None, now=None):
    """Write one ticket's UI approval for `head`; returns the path.

    The file carries the ticket, the full head and the stamp as
    JSON. Recording the same head twice is a no-op returning the
    path (first write wins, like a review record); a new head
    writes a new file, and the old one stays as audit. The file is
    published with an exclusive link, so two concurrent writers for
    one head keep the first write. Raises ValueError on an unusable
    repo, number or head, OSError when the state dir cannot take
    the record.
    """
    target = record_path(repo, number, head, env)
    if os.path.exists(target):
        return target
    repo, number = _check_ticket(repo, number)
    head = _check_head(head)
    moment = float(now if now is not None else time.time())
    payload = {
        "schema_version": SCHEMA_VERSION,
        "repo": repo,
        "number": number,
        "head": head,
        "at": moment,
    }
    paths.ensure_dir(os.path.dirname(target))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".ui-review.", suffix=".tmp")
    try:
        with paths.open_fd(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            return target
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    return target


def _usable_record(payload):
    """`payload` as a UI review record, or None when malformed. Pure."""
    if not isinstance(payload, dict):
        return None
    try:
        repo, number = _check_ticket(payload.get("repo"), payload.get("number"))
        head = _check_head(payload.get("head"))
    except ValueError:
        return None
    if payload.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
        return None
    return {"repo": repo, "number": number, "head": head}


def load_all(env=None):
    """Every recorded UI approval, oldest filename first.

    The one reader of the record dir: a missing dir reads empty
    (no review ever recorded); a torn file or a wrong-shaped
    record raises ValueError, so a broken record reads as unknown
    attention instead of silently hiding a waiting ticket.
    """
    root = record_dir(env)
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        if not name.endswith(RECORD_SUFFIX):
            continue
        target = os.path.join(root, name)
        try:
            with open(target, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError) as err:
            raise ValueError(f"ui review record {target} is not a ui review record") from err
        record = _usable_record(payload)
        if record is None:
            raise ValueError(f"ui review record {target} is not a ui review record")
        found.append(record)
    return found


def record_for(records, repo, number, head):
    """The record approving exactly `(repo, number, head)`, or None. Pure.

    The stored head must equal the asked head: two commits sharing
    a prefix never share a record. Anything unusable (a bad ticket,
    a short head, a malformed list) reads as no record, never an
    exception, so the waiting derivation stays total.
    """
    try:
        repo, number = _check_ticket(repo, number)
        head = _check_head(head)
    except ValueError:
        return None
    for record in records or ():
        if not isinstance(record, dict):
            continue
        if (
            record.get("repo") == repo
            and record.get("number") == number
            and str(record.get("head") or "").strip().lower() == head
        ):
            return record
    return None


def approving_heads(record_lists):
    """The latest approving review head per `(repo, number)`. Pure.

    `record_lists` maps ticket keys to oldest-first review record
    lists (the `reviewrecord.all_records` shape). Only the latest
    record decides: a latest `block` leaves no approving head even
    when an earlier round approved, since the ticket is back in fix
    flow, not waiting on a UI review. Anything unusable reads as no
    head.
    """
    found = {}
    for key, rounds in (record_lists or {}).items():
        if not isinstance(key, tuple) or len(key) != 2:
            continue
        repo, number = key
        try:
            _check_ticket(repo, number)
        except ValueError:
            continue
        if not isinstance(rounds, (list, tuple)) or not rounds:
            continue
        latest = rounds[-1]
        if not isinstance(latest, dict) or not reviewrecord.approves(latest):
            continue
        try:
            head = _check_head(latest.get("commit"))
        except ValueError:
            continue
        found[(str(repo), int(number))] = head
    return found


def waiting_rows(ticket_refs, approving, records, pairs=()):
    """The UI-waiting rows from plain data, sorted by ref. Pure.

    `ticket_refs` are `(tracker repo, number, title)` triples (the
    snapshot tickets spelling); `approving` maps `(short repo,
    number)` to the latest approving review head; `records` are
    recorded UI approvals (short spelling); `pairs` are
    `(short, tracker)` repo pairs resolving the two spellings, first
    win. A row lists only when the title requires a review, an
    approving head exists, and no record names exactly that head:
    a passed review lists nothing, a stale head lists the newer
    one, and a title outside the scope never lists. Each row
    carries `ref`, `head` and `title`; malformed refs skip.
    """
    short_of = {}
    for pair in pairs or ():
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        short, tracker = pair
        if isinstance(short, str) and isinstance(tracker, str):
            short_of.setdefault(tracker, short)
    rows = []
    for ref in ticket_refs or ():
        if not isinstance(ref, (list, tuple)) or len(ref) != 3:
            continue
        tracker, number, title = ref
        try:
            tracker = _check_tracker_repo(tracker)
            number = _check_number(number)
        except ValueError:
            continue
        if not requires_ui_review(title):
            continue
        short = short_of.get(tracker)
        if short is None:
            continue
        head = (approving or {}).get((short, number))
        if head is None:
            continue
        try:
            head = _check_head(head)
        except ValueError:
            continue
        if record_for(records, short, number, head) is not None:
            continue
        rows.append({"ref": f"{tracker}#{number}", "head": head, "title": title})
    rows.sort(key=lambda row: row["ref"])
    return rows


def collect_approving(sessions_root=None):
    """The latest approving review head per `(short repo, number)`.

    Scans the session tree the way the tickets section does (one
    listing, then `reviewrecord.all_records` per listed ticket dir)
    and keeps the approving join beside `approving_heads`, so the
    snapshot never hand-rolls the scan. An unreadable session root
    raises (the caller files it as unknown attention); one bad
    ticket reads as no head, never fatal. A missing session root
    reads empty (no reviewer ever ran).
    """
    root = sessions_root if sessions_root is not None else paths.sessions_dir()
    try:
        names = sorted(os.listdir(root))
    except FileNotFoundError:
        return {}
    record_lists = {}
    for name in names:
        parsed = paths.parse_ticket_dirname(name)
        if parsed is None:
            continue
        short, number = parsed
        try:
            found = reviewrecord.all_records(short, number, root)
        except Exception:  # noqa: BLE001 - one bad ticket reads no head, never fatal
            continue
        if found:
            record_lists[(short, number)] = found
    return approving_heads(record_lists)


def collect_waiting(tickets_view, pairs=(), sessions_root=None, env=None):
    """The UI-waiting rows for one snapshot tickets reading.

    `tickets_view` is the built tickets section rows (tracker
    spelling, with titles); merged rows never wait, since a merged
    ticket left the pipeline for the log. The approving heads come
    from the session scan and the approvals from the record dir;
    both readers raise through here (a missing tickets reading
    raises too), so the caller files the whole view as unknown
    instead of paging a reassuring empty list.
    """
    from korapy import tickets

    if not isinstance(tickets_view, list):
        raise ValueError(f"ui review needs a tickets reading, got {type(tickets_view).__name__}")
    refs = []
    for row in tickets_view:
        if not isinstance(row, dict):
            raise ValueError("ui review needs ticket rows, got a malformed row")
        stage = row.get("stage")
        if isinstance(stage, str) and stage in tickets.TERMINAL_STAGES:
            continue
        refs.append((row.get("repo"), row.get("number"), row.get("title")))
    approving = collect_approving(sessions_root)
    records = load_all(env)
    return waiting_rows(refs, approving, records, pairs)
