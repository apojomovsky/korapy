"""The agent peek: a bounded, read-only tail of one agent's session.

One reader over the session files: the live session of the ticket
and role (the most recently written activity file, whichever
directory holds it), through the runtime adapter's one
activity-file resolver, read from the end under a hard cap on bytes
and on entries (on lines for an explicit line request). Every line
carries its entry's timestamp in local time (the machine offset the
snapshot header already stamps), tool calls and results shortened to
one capped line by the tail renderer, and a session that is missing
or unreadable reads `not-available`, never an empty pane and never
an error. No writes, no quota ledger, no network here.
"""

import json
import os

from korapy import dashboard, paths, prompts, runtimes
from korapy.runtimes import tail as runtime_tail

#: Lines one peek returns at most for an explicit line request. The
#: one owner of the bound; the serve layer clamps any larger request
#: to it. The default document is entry-bounded instead (`MAX_ENTRIES`
#: below), so its line count is a consequence, never the cap.
MAX_LINES = 50

#: Entries one peek document keeps at most by default: the tail of the
#: session in entries, not lines, so a few long tool results cannot
#: crowd out the earlier messages. Every kept entry keeps its head row
#: (the tool target naming the call) and its count row naming the cut;
#: the newest multi-row entry alone keeps its bounded body too, so the
#: tail keeps its text. An explicit `last` still asks for lines
#: (clamped to `MAX_LINES` above).
MAX_ENTRIES = 40

#: Bytes one peek reads at first, from the end of the session file.
#: A session file can grow without bound while its agent works, so one
#: peek read never passes `WINDOW_MAX_BYTES` however long it runs.
MAX_BYTES = 32768

#: Entries one peek read reaches for before the line cap applies: the
#: byte window holds mostly roster noise on real muse streams, so the
#: read grows toward this many rendered entries.
MIN_ENTRIES = 40

#: Hard bound on one peek read in bytes: the window starts at
#: `MAX_BYTES` and quadruples toward `MIN_ENTRIES`, never past this.
WINDOW_MAX_BYTES = 1 << 20

#: Characters one peek line keeps at most: the tail renderer's own
#: width, so a peek line and a tail line shorten the same way. The
#: agent's own words keep the wider message width instead (below),
#: cut on a word boundary with the shared marker.
LINE_WIDTH = runtime_tail.WIDTH

#: Characters one peek `says` row keeps at most: the tail's own
#: message width, so a peek message and a tail message shorten the
#: same way, on a word boundary and never mid-word.
SAYS_WIDTH = runtime_tail.SAYS_WIDTH

#: Output rows one record keeps behind its head row: the entry reads
#: head, count, bounded body, so a 300-line result still leaves room
#: for the previous messages in the window. The TUI folds every kept
#: row under the head with the same `+N lines` words, so the count row
#: reads like every other hidden-lines marker.
MAX_ENTRY_BODY = 10

#: Rows one served default peek document keeps at most at the seam:
#: every kept entry reads head plus count at most, and the newest
#: multi-row entry alone keeps its bounded body too, so `MAX_ENTRIES`
#: entries never read past this. The serve layer clamps any larger
#: default document to it, whichever reader answered.
MAX_DEFAULT_ROWS = MAX_ENTRIES * 2 + MAX_ENTRY_BODY

#: Characters one peek timestamp keeps at most: an ISO stamp with an
#: offset is far shorter, so anything longer is a corrupt stamp.
STAMP_WIDTH = 64

#: The stamp word for a line with no time: a row with no time says
#: this, never `unknown`. The kind word for a genuinely unparseable
#: record stays `UNKNOWN_KIND` below: two facts, two words. The stamp
#: names no time (a fragment carries none, corruption none). The TUI
#: matches this word for the blank-time column, never for legitimate
#: rows; the pin lives in `tests/test_peek.py::PeekKinds`.
MISSING_STAMP = "--:--:--"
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

#: The envelope key carrying the record's own time on real muse streams
#: (microseconds since the epoch, beside `payload_type`/`payload`). An
#: explicit entry stamp above always wins; this is the fallback the
#: stream guarantees on every record.
ENVELOPE_STAMP_KEY = "recorded_at"

#: Magnitude floors telling seconds apart from milliseconds,
#: microseconds and nanoseconds since the epoch: real producers emit
#: all four, and reading a millisecond stamp as seconds lands ten
#: thousand years out (an invented time is worse than none).
_MS_FLOOR = 1e11
_US_FLOOR = 1e14
_NS_FLOOR = 1e17

NOT_AVAILABLE = {"state": "not-available", "lines": [], "truncated": False}


def _not_available():
    """A fresh not-available document: callers may hold or mutate it."""
    return {"state": "not-available", "lines": [], "truncated": False}


def _epoch_seconds(value):
    """`value` as epoch seconds, or None when it names no time (pure).

    Integers and floats convert by magnitude (seconds, milliseconds,
    microseconds, nanoseconds); digit strings convert the same way, so
    a bare epoch never shows as a raw number; anything else (bools,
    ISO stamps, blanks, other types) is not an epoch and reads None.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        plain = text.lstrip("+-")
        if not plain or plain.count(".") > 1 or not plain.replace(".", "", 1).isdigit():
            return None
        value = float(text)
    if not isinstance(value, (int, float)):
        return None
    magnitude = abs(float(value))
    if magnitude >= _NS_FLOOR:
        return float(value) / 1_000_000_000
    if magnitude >= _US_FLOOR:
        return float(value) / 1_000_000
    if magnitude >= _MS_FLOOR:
        return float(value) / 1_000
    return float(value)


def _stamp_of(entry):
    """One entry's timestamp as a local-offset ISO stamp, or `MISSING_STAMP`.

    Explicit stamps win in lookup order (an entry's own fields, then
    its payload's): numerics convert through `dashboard.now_iso`, the
    one local-time stamp, by magnitude, and ISO strings pass through
    as recorded (they already carry their offset). With no explicit
    stamp the stream envelope's `recorded_at` converts the same way.
    Anything else reads the missing word: a peek never invents a time.
    """
    if not isinstance(entry, dict):
        return MISSING_STAMP
    value = None
    for key in _STAMP_KEYS:
        if entry.get(key) not in (None, ""):
            value = entry.get(key)
            break
    if value is None and isinstance(entry.get("payload"), dict):
        for key in _STAMP_KEYS:
            if entry["payload"].get(key) not in (None, ""):
                value = entry["payload"].get(key)
                break
    if value is None:
        value = entry.get(ENVELOPE_STAMP_KEY)
    if isinstance(value, bool):
        return MISSING_STAMP
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip()):
        seconds = _epoch_seconds(value)
        if seconds is not None:
            try:
                return dashboard.now_iso(seconds)
            except (TypeError, ValueError, OverflowError, OSError):
                return MISSING_STAMP
        if isinstance(value, str):
            return value.strip()[:STAMP_WIDTH]
        return MISSING_STAMP
    return MISSING_STAMP


def cap_text(kind, text):
    """One peek row's text capped for its kind (pure).

    The agent's own words and the run prompt wrap in the pane instead
    of cutting, so they keep the tail's wider message width, cut on a
    word boundary with the shared marker; every other row keeps the
    line width, so a tool target still heads a single row. Either cap
    bounds bytes too (a few kilobytes at most), so a pathological
    paste cannot blow the pane.
    """
    if kind in (runtime_tail.SAYS, runtime_tail.PROMPT):
        return runtime_tail.says_line(text)
    return text[:LINE_WIDTH]


def _count_text(cut):
    """The count row text for `cut` hidden output rows (pure)."""
    return f"+{cut} lines" if cut != 1 else "+1 line"


def _run_id_of(entry):
    """One record's run id, else None (pure).

    The id rides in the payload's `run_stream`, the run the record
    belongs to; deltas, tool results and the terminal record of one
    turn share it. Anything else (older readers, roster noise) names
    no run, so the caller falls back to the text match.
    """
    if not isinstance(entry, dict):
        return None
    payload = entry.get("payload")
    if not isinstance(payload, dict):
        return None
    run = payload.get("run_stream")
    if not isinstance(run, dict):
        return None
    rid = run.get("id")
    return rid if isinstance(rid, str) and rid else None


def _take_newest(groups, max_lines):
    """Newest record rows within `max_lines`, each entry headed (pure).

    Whole newest records survive in order; a record with more than
    `MAX_ENTRY_BODY` output rows keeps its head row (the tool target
    naming the call), a count row naming the cut, and its newest body
    rows, so a kept output row is never an orphan and a 300-line
    result still leaves room for the previous messages. With fewer
    than two rows left a multi-row record waits for a wider window
    instead of keeping a marker-less head. The bound still holds: at
    most `max_lines` rows. `truncated` names whether any row was cut.
    """
    total = sum(len(group) for group in groups)
    if total <= max_lines:
        return [row for group in groups for row in group], False
    kept = []
    remaining = max_lines
    for group in reversed(groups):
        if remaining <= 0:
            break
        if len(group) == 1:
            kept.append(group)
            remaining -= 1
            continue
        if remaining < 2:
            # No room for a headed entry: keeping the head alone
            # would hide its cut with no count row, so the entry
            # waits for a wider window instead of reading marker-less.
            break
        head, body = group[0], group[1:]
        if len(group) <= remaining and len(body) <= MAX_ENTRY_BODY:
            kept.append(group)
            remaining -= len(group)
            continue
        keep_n = min(MAX_ENTRY_BODY, remaining - 2)
        cut = len(body) - keep_n
        rows = [head]
        if cut > 0:
            rows.append(
                {"at": head["at"], "kind": head["kind"], "text": _count_text(cut), "head": False}
            )
        rows.extend(body[len(body) - keep_n :] if keep_n else [])
        kept.append(rows)
        remaining -= len(rows)
    return [row for group in reversed(kept) for row in group], True


def _take_entries(groups, max_entries=MAX_ENTRIES):
    """Newest entries within `max_entries`, each headed (pure).

    Every kept entry keeps its head row (the tool target naming the
    call); a kept multi-row entry keeps its count row naming the cut,
    so an older entry reads head plus count, never a bare head and
    never a body. The newest multi-row entry alone keeps its bounded
    body too (head, count, newest `MAX_ENTRY_BODY` rows), so the tail
    keeps its text while older entries collapse. Whole newest entries
    survive in order; `truncated` names whether any entry was cut.
    """
    total = len(groups)
    if total <= max_entries:
        selected = list(groups)
        dropped = False
    else:
        selected = groups[total - max_entries :]
        dropped = True
    kept = []
    full_kept = False
    for group in reversed(selected):
        if len(group) == 1:
            kept.append(group)
            continue
        head, body = group[0], group[1:]
        if not full_kept:
            keep_n = min(MAX_ENTRY_BODY, len(body))
            cut = len(body) - keep_n
            rows = [head]
            if cut > 0:
                rows.append(
                    {
                        "at": head["at"],
                        "kind": head["kind"],
                        "text": _count_text(cut),
                        "head": False,
                    }
                )
            rows.extend(body[len(body) - keep_n :] if keep_n else [])
            kept.append(rows)
            full_kept = True
            continue
        kept.append(
            [
                head,
                {
                    "at": head["at"],
                    "kind": head["kind"],
                    "text": _count_text(len(body)),
                    "head": False,
                },
            ]
        )
    return [row for group in reversed(kept) for row in group], dropped


def _entry_groups(data):
    """Record row-groups from complete session bytes (pure).

    Only complete lines render (a line the agent is still writing
    waits for its newline, the tail's own rule), each through the
    tail's kind renderer so tool calls and results shorten identically.
    Every row carries its kind: `says` for the agent's words, `prompt`
    for the run header, the tool's own name for a tool call or result
    (or `error` for a failing outcome) with the one-line target heading
    its output lines, and `unknown` only for a genuinely unparseable
    line, with the reason as its text. Every row also carries whether
    it opens its session record (`head`): the first row each record
    renders reads `True` (a result's target, a lone `says` line) and
    the output behind it reads `False`, so the pane folds on the
    contract instead of re-inferring the boundary from the text shape.
    Consecutive streamed text fragments (muse `run.output.delta`
    records) join into one `says` row per maximal run: showing each
    fragment alone would flood the bounded peek with one row per
    fragment. A run ends at the next rendered row; skipped records
    (roster noise, blank text) never split a run. The joined row
    carries its newest fragment's stamp, the run's freshest time. The
    run's terminal record echoing the just-joined span shows once: the
    span already carries the turn. A terminal record whose run
    streamed any delta (tracked by its `run_stream` id) never renders
    even when tool results came between the fragments and the echo, so
    a finished turn shows its message once. Each group is one record's
    rows (or one joined span), oldest first; capping to entries or to
    lines happens in `_take_entries` and `_take_newest`.
    """
    end = data.rfind(b"\n") + 1
    groups = []
    pending = []
    pending_stamp = MISSING_STAMP
    streamed = set()

    def flush():
        """The joined span row for the pending fragments, else None."""
        if not pending:
            return None
        row = None
        for text in runtime_tail.render_fragments(pending):
            row = {
                "at": pending_stamp,
                "kind": runtime_tail.SAYS,
                "text": cap_text(runtime_tail.SAYS, text.strip()),
                "head": True,
            }
        pending.clear()
        return row

    for raw in data[:end].splitlines():
        text_line = raw.decode("utf-8", "replace")
        try:
            entry = json.loads(text_line)
        except ValueError:
            entry = None
        fragment = runtime_tail.fragment_text(entry)
        if fragment is not None:
            run_id = _run_id_of(entry)
            if run_id is not None:
                streamed.add(run_id)
            pending_stamp = _stamp_of(entry)
            pending.append(fragment)
            continue
        rendered = runtime_tail.render_kinds(text_line)
        if not rendered:
            continue
        span = flush()
        if span is not None:
            groups.append([span])
        stamp = _stamp_of(entry)
        rows = [
            {
                "at": stamp,
                "kind": kind,
                "text": cap_text(kind, text.strip()),
                "head": index == 0,
            }
            for index, (kind, text) in enumerate(rendered)
        ]
        if (
            isinstance(entry, dict)
            and entry.get("payload_type") == "run.terminal.completed"
            and _run_id_of(entry) in streamed
        ):
            continue
        if (
            span is not None
            and isinstance(entry, dict)
            and entry.get("payload_type") == "run.terminal.completed"
            and len(rows) == 1
            and rows[0]["kind"] == runtime_tail.SAYS
            and rows[0]["text"] == span["text"]
        ):
            continue
        groups.append(rows)
    span = flush()
    if span is not None:
        groups.append([span])
    return groups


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
    kind_word = (kind.strip() if isinstance(kind, str) and kind.strip() else DEFAULT_KIND)[
        :KIND_WIDTH
    ]
    text_word = text.strip() if isinstance(text, str) and text.strip() else runtime_tail.EMPTY_TEXT
    return {
        "at": (at if isinstance(at, str) and at else MISSING_STAMP)[:STAMP_WIDTH],
        "kind": kind_word,
        "text": cap_text(kind_word, text_word),
        "head": True if head is None else bool(head),
    }


def _entries(data, max_lines=None, max_entries=MAX_ENTRIES):
    """Peek lines from complete session bytes (pure).

    Row-groups from `_entry_groups`, then the newest entries survive:
    the newest `max_entries` through `_take_entries` by default (each
    kept entry headed, the newest multi-row entry with its bounded
    body, older entries head plus count), or the newest `max_lines`
    through `_take_newest` for an explicit line request.
    """
    groups = _entry_groups(data)
    if max_lines is None:
        return _take_entries(groups, max_entries)
    return _take_newest(groups, max_lines)


def read_peek_file(path, max_lines=None, max_bytes=MAX_BYTES, max_entries=MAX_ENTRIES):
    """The peek document for one session file (read-only, bounded).

    The document keeps the newest `max_entries` entries by default
    (every entry headed, the newest multi-row entry with its bounded
    body, older entries head plus count); an explicit `max_lines`
    keeps the newest lines instead. The window starts at `max_bytes`
    from the end of the file and quadruples toward `MIN_ENTRIES`
    rendered entries, never past `WINDOW_MAX_BYTES`: a 32 KiB window
    holds mostly roster noise on a real stream, so the peek reaches
    for entries, not just bytes. Past any window the first partial
    line drops out, so a shown line is always a whole entry. A missing
    or unreadable file reads `not-available`. `truncated` names
    whether a cap cut the view, so the page can say the peek is a
    tail, not the whole run. The window resolves from one open
    handle: offsets come from the handle's own end, and the handle is
    measured again after the last read, so the window and the flag
    always agree even when the session grows mid-read (a stale
    pre-stat would show the oldest lines as current with no tail
    marker).
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            window = min(max(0, max_bytes), WINDOW_MAX_BYTES)
            grown = False
            groups = []
            start = 0
            while True:
                start = max(0, file_size - window)
                handle.seek(start)
                data = handle.read(window)
                end = start + len(data)
                handle.seek(0, os.SEEK_END)
                grown = grown or handle.tell() > end
                if start > 0:
                    # The window starts mid-line: drop the partial
                    # head. Growth alone (start == 0) leaves whole
                    # lines, nothing to drop.
                    newline = data.find(b"\n")
                    data = data[newline + 1 :] if newline >= 0 else b""
                groups = _entry_groups(data)
                if len(groups) >= MIN_ENTRIES or start == 0 or window >= WINDOW_MAX_BYTES:
                    break
                window = min(max(window, 1) * 4, WINDOW_MAX_BYTES)
    except OSError:
        return _not_available()
    truncated = start > 0 or grown
    if max_lines is None:
        lines, cut = _take_entries(groups, max_entries)
    else:
        lines, cut = _take_newest(groups, max_lines)
    return {"state": "ready", "lines": lines, "truncated": truncated or cut}


def _activity_mtime(path):
    """`path`'s modification time, or None when it cannot be read (a pure miss)."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _inherited_runtime(ticket, sessions, want):
    """The newest same-role leaf's usable runtime name, else None.

    A legacy ticket root from before runtime recording carries no
    `runtime` file, so its own `recorded` read would default to the
    wrong adapter and hide the resumed run's log. The newest
    same-role leaf with a record names the runtime the ticket runs
    on, so the root's log resolves through the adapter that wrote
    it. The record reads through `runtimes.recorded_or_none`, the
    one record reader; a name no adapter accepts (a removed runtime,
    a typo) is no record either, so a dead name never poisons the
    live log. Read-only.
    """
    leaves = sorted(
        (session for session in sessions if session.path != ticket and session.role == want),
        key=lambda session: session.gen,
        reverse=True,
    )
    for leaf in leaves:
        name = runtimes.recorded_or_none(leaf.path)
        if name is None:
            continue
        try:
            runtimes.get(name)
        except runtimes.UnknownRuntime:
            continue
        return name
    return None


def _session_runtime(ticket, session_path, sessions, want):
    """The runtime name resolving one session dir.

    Every dir keeps its recorded runtime, except a legacy ticket root
    with no `runtime` file of its own: the root can hold one stream
    per adapter (a stale stream from one generation, the resumed
    run's from another), so every known adapter's activity file in
    the root is compared by modification time and the newest file's
    adapter wins; the newest same-role leaf's usable record (see
    `_inherited_runtime`) only breaks ties, so a mixed-adapter
    history cannot point the root at a stale stream. With no file at
    all the session's own default stands and the usual skip applies.
    """
    if session_path == ticket and runtimes.recorded_or_none(ticket) is None:
        inherited = _inherited_runtime(ticket, sessions, want)
        names = ([inherited] if inherited else []) + [
            name for name in runtimes.NAMES if name != inherited
        ]
        best = None
        for name in names:
            try:
                target = runtimes.get(name).activity_file(ticket)
            except OSError:
                continue
            if target is None:
                continue
            mtime = _activity_mtime(target)
            if mtime is None:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, name)
        if best is not None:
            return best[1]
        return inherited or runtimes.recorded(session_path)
    return runtimes.recorded(session_path)


def _live_session(repo, number, role=None, env=None, root=None):
    """The session dir holding the newest activity of one ticket and role, or None.

    Every same-role session (role generation dirs, plus the legacy
    ticket root when its recorded role matches, checked through
    `prompts.legacy_role_strict`, the one role-record resolver)
    resolves its activity file through its runtime's adapter
    (`_session_runtime`, the one runtime resolver: a legacy root with
    no record of its own inherits the newest same-role leaf's, so a
    resumed run writing outside any leaf still resolves through the
    adapter that wrote it); the newest file by modification time
    wins, so the peek follows the session the live unit is writing,
    whichever directory holds it. Generation order is only the
    tie-break (then the path), so the pick stays deterministic. This
    differs from `prompts.newest_session` (which `korapy tail` uses):
    generation order there, activity time here. Sessions with an
    unknown adapter, no activity file, or an unreadable file are
    skipped; None when no session has activity or the ticket name is
    bad. Read-only: no writes, no quota ledger, no network.
    """
    want = str(role or "") or prompts.DEFAULT_ROLE
    try:
        ticket = paths.ticket_session_dir(repo, number, env=env, root=root)
    except Exception:  # noqa: BLE001 - a bad name is a miss, never a crash
        return None
    try:
        sessions = prompts.ticket_sessions(repo, number, env=env, root=root)
    except Exception:  # noqa: BLE001 - a bad name is a miss, never a crash
        return None
    best = None
    for session in sessions:
        if session.path == ticket:
            try:
                if prompts.legacy_role_strict(ticket) != want:
                    continue
            except Exception:  # noqa: BLE001 - a damaged role record skips, never crashes
                continue
            generation = (0, 0)
        elif session.role != want:
            continue
        else:
            generation = (1, session.gen)
        try:
            adapter = runtimes.get(_session_runtime(ticket, session.path, sessions, want))
            target = adapter.activity_file(session.path)
        except Exception:  # noqa: BLE001 - an unknown runtime is a miss, never a crash
            continue
        if target is None:
            continue
        mtime = _activity_mtime(target)
        if mtime is None:
            continue
        key = (mtime, generation, session.path)
        if best is None or key > best[0]:
            best = (key, session.path)
    return best[1] if best is not None else None


def _live_activity_target(repo, number, role=None, env=None, root=None):
    """`(session dir, activity file)` for the live session, or `(None, None)`.

    The one session-plus-target resolver the detail view reads: the
    session is the one holding the newest activity file (see
    `_live_session`), and its activity file resolves through its
    runtime's adapter (`_session_runtime`, the one runtime resolver).
    Any miss along that chain (a bad ticket name, no session, no
    activity yet, an unreadable file) reads `(None, None)`, never an
    exception and never a guess. Read-only.
    """
    session = _live_session(repo, number, role, env=env, root=root)
    if session is None:
        return (None, None)
    want = str(role or "") or prompts.DEFAULT_ROLE
    try:
        ticket = paths.ticket_session_dir(repo, number, env=env, root=root)
        sessions = prompts.ticket_sessions(repo, number, env=env, root=root)
    except Exception:  # noqa: BLE001 - a bad name is a miss, never a crash
        return (None, None)
    try:
        adapter = runtimes.get(_session_runtime(ticket, session, sessions, want))
        target = adapter.activity_file(session)
    except Exception:  # noqa: BLE001 - an unknown runtime is a miss, not a crash
        return (None, None)
    if target is None:
        return (None, None)
    return (session, target)


def latest_transcript_at(repo, number, role=None, root=None, env=None):
    """Epoch seconds of the newest transcript event, or None (read-only).

    The one transcript-time resolver the snapshot and the status word
    read: the modification time of the live session's activity file
    through `_live_activity_target` (the same session-plus-target the
    detail view reads), so the classifier and the pane agree on which
    file is live. A transcript write and a command write land in the
    same activity file, so the mtime is the newest transcript or
    command event time. Any miss reads None, never a guess.
    """
    _session, target = _live_activity_target(repo, number, role, env=env, root=root)
    if target is None:
        return None
    return _activity_mtime(target)


def peek_for_ticket(repo, number, role=None, last=None, root=None, env=None):
    """The peek document for one ticket's live session of `role`.

    The session and its activity file resolve through
    `_live_activity_target` (the one session-plus-target resolver the
    transcript time shares), and its activity file resolves through its
    runtime's adapter (`_session_runtime`, the one runtime
    resolver). Any miss
    along that chain (a bad ticket name, no session, no activity yet,
    an unreadable file) reads `not-available`, never an exception:
    the pane states the miss instead of guessing. With no `last` the
    document keeps the newest entries (`MAX_ENTRIES`); an explicit
    `last` keeps the newest lines instead, clamped to `MAX_LINES`.
    """
    _session, target = _live_activity_target(repo, number, role, env=env, root=root)
    if target is None:
        return _not_available()
    if last is None:
        return read_peek_file(target)
    return read_peek_file(target, max_lines=max(0, min(int(last), MAX_LINES)))
