"""The agent peek: a bounded, read-only tail of one agent's session.

One reader over the session files: the newest session of the ticket
and role, through the runtime adapter's one activity-file resolver,
read from the end under a hard cap on bytes and on lines. Every line
carries its entry's timestamp in local time (the machine offset the
snapshot header already stamps), tool calls and results shortened to
one capped line by the tail renderer, and a session that is missing
or unreadable reads `not-available`, never an empty pane and never
an error. No writes, no quota ledger, no network here.
"""

import json
import os

from korapy import dashboard, prompts, runtimes
from korapy.runtimes import tail as runtime_tail

#: Lines one peek returns at most. The one owner of the bound; the
#: serve layer clamps any larger request to it.
MAX_LINES = 50

#: Bytes one peek reads at most, from the end of the session file.
#: A session file can grow without bound while its agent works, so
#: the peek never reads more than this however long it runs.
MAX_BYTES = 32768

#: Characters one peek line keeps at most: the tail renderer's own
#: width, so a peek line and a tail line shorten the same way.
LINE_WIDTH = runtime_tail.WIDTH

#: Characters one peek timestamp keeps at most: an ISO stamp with an
#: offset is far shorter, so anything longer is a corrupt stamp.
STAMP_WIDTH = 64

#: The stamp word for a line with no time, and the kind word for a
#: genuinely unparseable record: two facts sharing one word. The
#: stamp names no time (a fragment carries none, corruption none);
#: the kind names no entry (the line is not a record the tail knows),
#: and its text always says why. The TUI matches this word for the
#: blank-time column, never for legitimate rows; the pin lives in
#: `tests/test_peek.py::PeekKinds`.
MISSING_STAMP = "unknown"
UNKNOWN_KIND = runtime_tail.UNKNOWN

#: Characters one peek kind keeps at most: kinds are the tail's own
#: short words (`says`, `result`, `error`, `unknown`) or a tool name,
#: so anything longer is a corrupt reader, never a tool.
KIND_WIDTH = 32

#: The kind for a reader row that names none (an older reader): the
#: agent's words, the neutral text reading, never `unknown`, which is
#: reserved for diagnosed corruption.
DEFAULT_KIND = runtime_tail.SAYS

#: Entry keys that carry the entry's own timestamp, in lookup order.
_STAMP_KEYS = ("timestamp", "ts", "time", "at", "created_at")

NOT_AVAILABLE = {"state": "not-available", "lines": [], "truncated": False}


def _not_available():
    """A fresh not-available document: callers may hold or mutate it."""
    return {"state": "not-available", "lines": [], "truncated": False}


def _stamp_of(entry):
    """One entry's timestamp as a local-offset ISO stamp, or `MISSING_STAMP`.

    Numeric stamps (epoch seconds) convert through
    `dashboard.now_iso`, the one local-time stamp; string stamps pass
    through as recorded (they already carry their offset). Anything
    else reads the missing word: a peek never invents a time.
    """
    if not isinstance(entry, dict):
        return MISSING_STAMP
    value = None
    for key in _STAMP_KEYS:
        if entry.get(key) is not None:
            value = entry.get(key)
            break
    if value is None and isinstance(entry.get("payload"), dict):
        for key in _STAMP_KEYS:
            if entry["payload"].get(key) is not None:
                value = entry["payload"].get(key)
                break
    if isinstance(value, bool):
        return MISSING_STAMP
    if isinstance(value, (int, float)):
        try:
            return dashboard.now_iso(float(value))
        except (TypeError, ValueError, OverflowError, OSError):
            return MISSING_STAMP
    if isinstance(value, str) and value.strip():
        return value.strip()[:STAMP_WIDTH]
    return MISSING_STAMP


def _entries(data, max_lines):
    """Peek lines from complete session bytes (pure).

    Only complete lines render (a line the agent is still writing
    waits for its newline, the tail's own rule), each through the
    tail's kind renderer so tool calls and results shorten identically,
    and only the newest `max_lines` survive. Every line carries its
    kind: `says` for the agent's words, the tool's own name for a tool
    call, `result` (or `error` for a failing outcome) for a result with
    its output lines behind the summary, and `unknown` only for a
    genuinely unparseable line, with the reason as its text. Every
    line also carries whether it opens its session record (`head`):
    the first row each record renders reads `True` (a result's
    summary, a lone `says` line) and the output behind it reads
    `False`, so the pane folds on the contract instead of
    re-inferring the boundary from the summary's text shape.
    Consecutive streamed text fragments (muse `run.output.delta`
    records, which carry no timestamp) join into one `says` line per
    maximal run: showing each fragment alone would flood the bounded
    peek with one line per fragment. A run ends at the next rendered
    line; skipped records (roster noise, blank text) never split a
    run. The joined line carries its newest fragment's stamp, the
    run's freshest time.
    """
    end = data.rfind(b"\n") + 1
    lines = []
    pending = []
    pending_stamp = MISSING_STAMP

    def flush():
        if not pending:
            return
        for text in runtime_tail.render_fragments(pending):
            lines.append(
                {
                    "at": pending_stamp,
                    "kind": runtime_tail.SAYS,
                    "text": text.strip()[:LINE_WIDTH],
                    "head": True,
                }
            )
        pending.clear()

    for raw in data[:end].splitlines():
        text_line = raw.decode("utf-8", "replace")
        try:
            entry = json.loads(text_line)
        except ValueError:
            entry = None
        fragment = runtime_tail.fragment_text(entry)
        if fragment is not None:
            pending_stamp = _stamp_of(entry)
            pending.append(fragment)
            continue
        rendered = runtime_tail.render_kinds(text_line)
        if not rendered:
            continue
        flush()
        stamp = _stamp_of(entry)
        for index, (kind, text) in enumerate(rendered):
            lines.append(
                {
                    "at": stamp,
                    "kind": kind,
                    "text": text.strip()[:LINE_WIDTH],
                    "head": index == 0,
                }
            )
    flush()
    truncated = len(lines) > max_lines
    if truncated:
        lines = lines[len(lines) - max_lines :]
    return lines, truncated


def normalize_line(row):
    """One served peek row from any reader's row (pure).

    The one row normalizer the live handler and the fixture reader
    share, so the two agree on every bound and default: stamps and
    texts capped, a blank kind reading `DEFAULT_KIND`, a missing
    `head` mark opening its own entry, and a bare `unknown` saying
    why in the text (`NOT_A_RECORD` for a row that is no record at
    all, `EMPTY_TEXT` for one with no usable text, the way
    `render_kinds` names corruption).
    """
    if not isinstance(row, dict):
        return {
            "at": MISSING_STAMP,
            "kind": UNKNOWN_KIND,
            "text": runtime_tail.NOT_A_RECORD,
            "head": True,
        }
    at = row.get("at")
    kind = row.get("kind")
    text = row.get("text")
    head = row.get("head")
    return {
        "at": (at if isinstance(at, str) and at else MISSING_STAMP)[:STAMP_WIDTH],
        "kind": (kind.strip() if isinstance(kind, str) and kind.strip() else DEFAULT_KIND)[
            :KIND_WIDTH
        ],
        "text": (
            text.strip() if isinstance(text, str) and text.strip() else runtime_tail.EMPTY_TEXT
        )[:LINE_WIDTH],
        "head": True if head is None else bool(head),
    }


def read_peek_file(path, max_lines=MAX_LINES, max_bytes=MAX_BYTES):
    """The peek document for one session file (read-only, bounded).

    At most `max_bytes` are read, from the end of the file; past the
    byte cap the first partial line drops out, so a shown line is
    always a whole entry. A missing or unreadable file reads
    `not-available`. `truncated` names whether either cap cut the
    view, so the page can say the peek is a tail, not the whole run.
    The window resolves from one open handle: the offset comes from
    the handle's own end, and the handle is measured again after the
    read, so the window and the flag always agree even when the
    session grows mid-read (a stale pre-stat would show the oldest
    lines as current with no tail marker).
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - max_bytes)
            handle.seek(start)
            data = handle.read(max_bytes)
            end = handle.tell()
            handle.seek(0, os.SEEK_END)
            grown = handle.tell() > end
    except OSError:
        return _not_available()
    truncated = start > 0 or grown
    if start > 0:
        # The window starts mid-line: drop the partial head. Growth
        # alone (start == 0) leaves whole lines, nothing to drop.
        newline = data.find(b"\n")
        data = data[newline + 1 :] if newline >= 0 else b""
    lines, cut = _entries(data, max_lines)
    return {"state": "ready", "lines": lines, "truncated": truncated or cut}


def peek_for_ticket(repo, number, role=None, last=None, root=None, env=None):
    """The peek document for one ticket's newest session of `role`.

    The session resolves through `prompts.newest_session`, the one
    session-layout resolver, and its activity file through the
    recorded runtime's adapter, the one activity resolver. Any miss
    along that chain (a bad ticket name, no session, no activity yet,
    an unreadable file) reads `not-available`, never an exception:
    the pane states the miss instead of guessing.
    """
    try:
        session = prompts.newest_session(repo, number, role, env=env, root=root)
    except Exception:  # noqa: BLE001 - a bad name or role record is a miss, not a crash
        return _not_available()
    if session is None:
        return _not_available()
    try:
        adapter = runtimes.get(runtimes.recorded(session))
        target = adapter.activity_file(session)
    except Exception:  # noqa: BLE001 - an unknown runtime is a miss, not a crash
        return _not_available()
    if target is None:
        return _not_available()
    limit = MAX_LINES if last is None else max(0, min(int(last), MAX_LINES))
    return read_peek_file(target, max_lines=limit)
