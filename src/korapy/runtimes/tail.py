"""An agent's live activity, from its session file, in one line per step.

Two event formats are read, told apart by their shape: omp's session
`.jsonl` (assistant messages with tool calls and text) and muse's
`--json` stream (records with a `payload_type` and a `payload`). Each
shows the agent's tool calls with their tool name or outcome, and what
it says. Thinking, tool output, steps and the prompt are left out, except
that a muse run header shows the prompt that started the run.
"""

import json
import sys

WIDTH = 200


def _one_line(text):
    return " ".join(text.split())[:WIDTH]


def _dict(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    """`value` when it is a non-blank string, else None: any other type is no text."""
    return value if isinstance(value, str) and value.strip() else None


def render(line):
    """Display lines for one session entry; [] for anything else."""
    try:
        entry = json.loads(line)
    except ValueError:
        return []
    if not isinstance(entry, dict):
        return []
    if isinstance(entry.get("payload_type"), str):
        return _render_muse(entry)
    message = _dict(entry.get("message"))
    if message.get("role") != "assistant":
        return []
    content = message.get("content")
    out = []
    for item in content if isinstance(content, list) else ():
        kind = _dict(item).get("type")
        if kind == "toolCall":
            args = json.dumps(item.get("arguments") or {})
            label = item.get("intent") or item.get("name") or "tool"
            out.append(_one_line(f"-> {label} | {args}"))
        elif kind == "text" and _text(item.get("text")):
            out.append("   " + _one_line(item["text"]))
    return out


#: Muse `--json` records shown as the agent's visible text, with the
#: payload key holding that text. One table, so a listed type always has
#: its key: a type with no usable key shows nothing instead of throwing.
_MUSE_TEXT = {
    "run.lifecycle.started": "prompt",
    "run.output.delta": "text",
    "run.terminal.completed": "text",
}

#: Record types whose text is one streamed fragment of the visible
#: reply, not a complete line. `render` still shows each fragment
#: alone (per-record lines for `korapy tail`); the peek joins each
#: maximal run of fragments into a single line instead, so a long
#: reply cannot flood its bounded window one fragment per line.
FRAGMENT_TYPES = frozenset({"run.output.delta"})

#: The peek row kinds: the agent's own words, a tool call (whose kind
#: is the tool's own name), a tool result, a failing result, and a
#: diagnosed-unparseable record. The peek pane shows the kind word in
#: its own column, so `unknown` never stands in for a real entry: it
#: reads only here, with the reason as the text.
SAYS = "says"
RESULT = "result"
ERROR = "error"
UNKNOWN = "unknown"

#: Tool-result outcomes that read as errors, matched case-insensitively
#: on the stripped outcome: anything else (including a missing outcome)
#: reads as a plain result.
ERROR_OUTCOMES = frozenset({"error", "failed", "failure"})

#: Why one record reads `unknown`: never JSON, JSON but not an object,
#: or an object of neither known shape. Fixed strings, never echoed
#: record bytes, so a corrupt line cannot leak a path or a token.
NOT_JSON = "not JSON"
NOT_A_RECORD = "not a record"
UNKNOWN_SHAPE = "unknown record shape"


def fragment_text(entry):
    """The verbatim streamed fragment of one fragment record, else None.

    Only records in FRAGMENT_TYPES with a non-empty string payload
    text count: the text key comes from the one `_MUSE_TEXT` table,
    so the two can never disagree, and even a whitespace-only
    fragment counts (it can join two words), so blankness is judged
    on the joined span, not here. Anything else is not a fragment,
    so the peek renders it through `render` as usual.
    """
    if not isinstance(entry, dict):
        return None
    if entry.get("payload_type") not in FRAGMENT_TYPES:
        return None
    key = _MUSE_TEXT.get(entry["payload_type"])
    if key is None:
        return None
    text = _dict(entry.get("payload")).get(key)
    return text if isinstance(text, str) and text else None


def render_fragments(fragments):
    """Display lines for joined streamed fragments: 0 or 1 line.

    The concatenation one-lines exactly like a single delta record,
    so the peek fold and the tail renderer shorten the same way. An
    empty or all-blank span shows nothing.
    """
    if not fragments:
        return []
    text = _one_line("".join(fragments))
    return ["   " + text] if text else []


def _render_tool_result(payload):
    """One `tool.result` record: `-> <tool> | <outcome>`, collapsed to one line.

    The record carries the full tool output in `text` and, for edits, an
    `edit_facts` summary; the tail shows only the tool name and the
    `correlation_facts` outcome. A record without those facts is not a
    result yet and shows nothing.
    """
    facts = _dict(payload.get("correlation_facts"))
    if not facts:
        return []
    tool = facts.get("tool_name") or "tool"
    outcome = facts.get("outcome") or "unknown"
    return [_one_line(f"-> {tool} | {outcome}")]


def _render_muse(entry):
    """One muse `--json` stream record.

    The run header shows the starting prompt, a delta and the terminal
    record show their text, and a tool result shows its tool and outcome.
    Usage, subagent roster noise, prompt duplicates, tool output chunks,
    reconciliation and link records show nothing. Anything else is
    skipped, so unknown record types never misrender.
    """
    if entry["payload_type"] == "tool.result":
        return _render_tool_result(_dict(entry.get("payload")))
    key = _MUSE_TEXT.get(entry["payload_type"])
    if key is None:
        return []
    payload = _dict(entry.get("payload"))
    text = _text(payload.get(key))
    if text is None:
        return []
    return ["   " + _one_line(text)]


def _result_kind(outcome):
    """`ERROR` for a failing tool-result outcome, else `RESULT` (pure).

    The outcome is the stream's own word, matched case-insensitively
    on the stripped text; a missing or unrecognized outcome is a plain
    result, never an error and never a guess.
    """
    if isinstance(outcome, str) and outcome.strip().lower() in ERROR_OUTCOMES:
        return ERROR
    return RESULT


#: Tool-name prefix of the result tools whose `text` carries a
#: subagent verdict blob: only those bodies read the short status
#: summary below, so every other tool keeps today's rendering and
#: no real output is ever hidden behind a summary.
_SUBAGENT_TOOL_PREFIX = "subagent"


def _is_subagent_tool(tool):
    """Whether `tool` names a subagent result tool (pure)."""
    return isinstance(tool, str) and tool.startswith(_SUBAGENT_TOOL_PREFIX)


#: Result-body keys naming the short human status of a JSON result
#: body, in lookup order: a subagent verdict blob carries its status
#: under one of these, so the peek reads the status (`accepted`)
#: instead of raw JSON.
_STATUS_KEYS = ("status", "verdict", "outcome", "state", "result", "conclusion", "decision")

#: Keys of the chunk wrapper a real bash result carries as its `text`.
#: A body carrying the full wrapper key set keeps today's rendering
#: (the real-session peek work owns that shape); only a JSON body
#: without the full set reads the status summary below, so a verdict
#: blob that merely shares one key still reads instead of raw JSON,
#: while the common bash result never changes shape here.
_WRAPPER_KEYS = frozenset({"command", "description", "output"})


def _status_of(value):
    """The short human status of a JSON object body, else None (pure).

    The first non-blank string under a status key wins; a list of
    plain values under one joins the same way, so a `verdict` list
    still reads instead of raw JSON. Anything else is no status.
    """
    for key in _STATUS_KEYS:
        text = value.get(key)
        if isinstance(text, str):
            text = " ".join(text.split())
            if text:
                return text
        elif (
            isinstance(text, list)
            and text
            and all(
                isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in text
            )
        ):
            return _one_line(", ".join(str(item) for item in text)) or None
    return None


def _json_summary(value):
    """A readable one-line summary of a JSON result body, else None (pure).

    A JSON object reads its status with its counts (every integer
    beside it) behind it: `accepted, count 2`. A JSON array of plain
    values joins them, any other array reads its length. A body with
    neither a status nor a count has no readable target and reads
    None, so the caller falls back to the `-> tool | outcome` summary
    alone instead of raw JSON.
    """
    if isinstance(value, dict):
        status = _status_of(value)
        counts = [
            f"{key} {number}"
            for key, number in value.items()
            if isinstance(number, int) and not isinstance(number, bool)
        ]
        summary = ", ".join(([status] if status else []) + counts)
        return _one_line(summary) if summary else None
    if isinstance(value, list):
        if not value:
            return None
        if all(
            isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in value
        ):
            return _one_line(", ".join(str(item) for item in value)) or None
        return _one_line(f"{len(value)} items")
    return None


def _plain_rows(text):
    """One capped row per non-blank line of `text` (pure)."""
    rows = []
    for raw in text.splitlines():
        one = _one_line(raw)
        if one:
            rows.append(one)
    return rows


def _result_body(payload, tool):
    """Readable output rows for one `tool.result` payload (pure).

    Plain text bodies read line by line, as before, and so does any
    body from a tool outside the subagent family: only a subagent
    verdict blob reads the short status summary, so other tools keep
    today's rendering and none of their output is hidden. A subagent
    body that parses as a JSON object or array never reads raw: an
    object carrying the full wrapper key set keeps today's lines,
    while any other JSON body reads its short status summary
    (`accepted, count 2`), or nothing when it names neither a status
    nor a count, so the `-> tool | outcome` head stands alone
    instead of raw JSON.
    """
    text = payload.get("text")
    if not isinstance(text, str):
        return []
    if not _is_subagent_tool(tool):
        return _plain_rows(text)
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, (dict, list)) and not (
        isinstance(body, dict) and _WRAPPER_KEYS <= body.keys()
    ):
        summary = _json_summary(body)
        return [summary] if summary else []
    rows = []
    for raw in text.splitlines():
        one = _one_line(raw)
        if not one:
            continue
        try:
            item = json.loads(one)
        except ValueError:
            item = None
        if isinstance(item, (dict, list)) and not (
            isinstance(item, dict) and _WRAPPER_KEYS <= item.keys()
        ):
            summary = _json_summary(item)
            if summary:
                rows.append(summary)
            continue
        rows.append(one)
    return rows


def _result_kinds(payload):
    """`(kind, text)` rows for one `tool.result` payload (pure).

    The head row is the one-line `-> <tool> | <outcome>` summary the
    tail shows, so the two agree; each non-blank output line follows
    as its own row, so the peek can fold them under the summary with
    a `+N lines` marker and unfold them in full elsewhere. A JSON
    object or array body from a subagent result tool never reads
    raw: it reads its short status summary (`_result_body`), or
    nothing when it names neither a status nor a count; any other
    tool keeps today's line-by-line rendering. A record without
    `correlation_facts` is not a result yet and shows nothing.
    """
    facts = _dict(payload.get("correlation_facts"))
    if not facts:
        return []
    tool = facts.get("tool_name") or "tool"
    outcome = facts.get("outcome") or UNKNOWN
    head = (_result_kind(facts.get("outcome")), _one_line(f"-> {tool} | {outcome}"))
    return [head] + [(head[0], line) for line in _result_body(payload, tool)]


def _kinds_muse(entry):
    """`(kind, text)` rows for one muse `--json` record (pure).

    Text records read `SAYS`, results read `RESULT` (or `ERROR` for a
    failing outcome, with their output lines behind the summary), and
    anything else shows nothing: roster noise, thinking, usage and
    future record types never split a peek span and never misrender.
    """
    if entry["payload_type"] == "tool.result":
        return _result_kinds(_dict(entry.get("payload")))
    key = _MUSE_TEXT.get(entry["payload_type"])
    if key is None:
        return []
    text = _text(_dict(entry.get("payload")).get(key))
    if text is None:
        return []
    return [(SAYS, _one_line(text))]


def _kinds_omp(entry):
    """`(kind, text)` rows for one omp session message (pure).

    The agent's text reads `SAYS`; a tool call reads the tool's own
    name (the `name`, never the intent) with the one-line arguments as
    its target. Anything but an assistant message shows nothing.
    """
    message = _dict(entry.get("message"))
    if message.get("role") != "assistant":
        return []
    content = message.get("content")
    out = []
    for item in content if isinstance(content, list) else ():
        kind = _dict(item).get("type")
        if kind == "toolCall":
            args = json.dumps(_dict(item).get("arguments") or {})
            out.append((_text(item.get("name")) or "tool", _one_line(args)))
        elif kind == "text" and _text(item.get("text")):
            out.append((SAYS, _one_line(item["text"])))
    return out


def render_kinds(line):
    """`(kind, text)` rows for one session line; [] to skip it (pure).

    The peek's structured read: text lines carry their kind (`says`,
    a tool name, `result`, `error`) and a genuinely unparseable line
    carries `unknown` with the reason as its text, so the pane can
    reserve the `unknown` word for real corruption. Blank lines are
    no record and skip; valid but uninteresting records (roster noise,
    non-assistant messages, future types) skip too, so they never
    split a fragment span.
    """
    try:
        entry = json.loads(line)
    except ValueError:
        return [] if not line.strip() else [(UNKNOWN, NOT_JSON)]
    if not isinstance(entry, dict):
        return [(UNKNOWN, NOT_A_RECORD)]
    if isinstance(entry.get("payload_type"), str):
        return _kinds_muse(entry)
    if isinstance(entry.get("message"), dict):
        return _kinds_omp(entry)
    return [(UNKNOWN, UNKNOWN_SHAPE)]


def show(path, last=None, out=None, offset=0):
    """Print the complete entries from `offset`, only the last `last` when given.

    Returns the offset after the last complete line, so a caller that polls the
    file can resume there and pick up a line the agent was still writing.
    """
    out = out or sys.stdout
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read()
    end = data.rfind(b"\n") + 1
    lines = []
    for raw in data[:end].splitlines():
        lines.extend(render(raw.decode("utf-8", "replace")))
    if last is not None:
        lines = lines[max(0, len(lines) - last) :]
    for line in lines:
        print(line, file=out, flush=True)
    return offset + end
