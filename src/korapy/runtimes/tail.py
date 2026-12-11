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

#: Characters one agent message (`says`) row keeps at most: messages
#: wrap in the pane instead of cutting, so the cap only guards a
#: pathological paste, far past the tool-row width. The bound is in
#: characters, so any message fits in about 8 KiB of UTF-8.
SAYS_WIDTH = 2000

#: The cut marker for a capped message: the shared ellipsis, so a cut
#: message never passes as whole.
SAYS_MARK = "\u2026"


def _one_line(text):
    return " ".join(text.split())[:WIDTH]


def _cut_words(one, width):
    """`one` capped at `width` characters on a word boundary (pure).

    A short line passes through whole; a long one keeps the longest
    word-boundary prefix with the cut marker, so a capped message is
    never cut mid-word. A single word past the width still cuts hard,
    marked all the same.
    """
    if len(one) <= width:
        return one
    return one[:width].rsplit(" ", 1)[0] + SAYS_MARK


def says_line(text):
    """One agent message as a single capped row (pure).

    Whitespace collapses like `_one_line`, then the message keeps the
    wider `SAYS_WIDTH`, cut on a word boundary with the shared marker:
    the pane wraps messages instead of cutting them, so only a
    pathological paste ever reaches the cap.
    """
    return _cut_words(" ".join(text.split()), SAYS_WIDTH)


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
            out.append("   " + says_line(item["text"]))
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

#: The peek row kinds: the agent's own words, the run prompt that
#: started the run, a tool call or result (whose kind is the tool's
#: own name), a failing result, and a diagnosed-unparseable record.
#: The peek pane shows the kind word in its own column, so `unknown`
#: never stands in for a real entry: it reads only here, with the
#: reason as the text. `result` stays for readers of older captures
#: and for results that name no tool; new results head under the
#: tool name.
SAYS = "says"
PROMPT = "prompt"
RESULT = "result"
ERROR = "error"
UNKNOWN = "unknown"

#: Tool-result outcomes that read as errors, matched case-insensitively
#: on the stripped outcome: anything else (including a missing outcome)
#: reads as a plain result.
ERROR_OUTCOMES = frozenset({"error", "failed", "failure"})

#: The outcome word for a result with no text and no outcome: the
#: summary names the miss instead of reading `unknown`, which stays
#: reserved for diagnosed corruption.
NO_OUTPUT = "no output"

#: Why one record reads `unknown`: never JSON, JSON but not an object,
#: or an object of neither known shape. Fixed strings, never echoed
#: record bytes, so a corrupt line cannot leak a path or a token.
#: The serve peek reuses these words for reader rows that are no
#: record at all, plus `EMPTY_TEXT` for a row with no usable text.
NOT_JSON = "not JSON"
NOT_A_RECORD = "not a record"
UNKNOWN_SHAPE = "unknown record shape"
EMPTY_TEXT = "empty text"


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
    text = says_line("".join(fragments))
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
    return ["   " + says_line(text)]


def _result_kind(outcome):
    """`ERROR` for a failing tool-result outcome, else `RESULT` (pure).

    The outcome is the stream's own word, matched case-insensitively
    on the stripped text; a missing or unrecognized outcome is a plain
    result, never an error and never a guess.
    """
    if isinstance(outcome, str) and outcome.strip().lower() in ERROR_OUTCOMES:
        return ERROR
    return RESULT


#: Payload keys of the chunk wrapper a real bash result carries as
#: its `text`: the run's one-line target (`command`, else the readable
#: `description`) and its `output`, so the entry heads the target and
#: folds the output behind it. Only a body carrying the `chunk_id`
#: marker below counts as a wrapper: a bare object with the same keys
#: but no marker is not a chunk the stream wrote.
_WRAPPER_KEYS = frozenset({"command", "description", "output"})

#: The key marking a real chunk wrapper: every wrapper the stream
#: writes carries its chunk id beside the target and the output.
_CHUNK_KEY = "chunk_id"


def _is_chunk_wrapper(body):
    """Whether `body` is a real chunk wrapper (pure).

    A real wrapper carries its `chunk_id` marker beside the target
    keys (`command`, `description`, `output`); a bare object with the
    same keys but no marker is not a chunk the stream wrote, so it
    reads as plain text instead of unwrapping.
    """
    return isinstance(body, dict) and _CHUNK_KEY in body and bool(_WRAPPER_KEYS.intersection(body))


def _wrapper_target(body):
    """The one-line target of a wrapper-JSON result body, else None (pure).

    The wrapper carries the `command` the agent ran, else the readable
    `description`; either reads one-lined and capped, so a long command
    still heads a single row.
    """
    for key in ("command", "description"):
        target = _text(body.get(key))
        if target is not None:
            return _one_line(target)
    return None


def _body_lines(output):
    """One-lined non-blank rows of a result output string (pure)."""
    lines = []
    if isinstance(output, str):
        for raw in output.splitlines():
            one = _one_line(raw)
            if one:
                lines.append(one)
    return lines


def _result_target(payload):
    """The `(head, body)` of one `tool.result` payload, else `(None, [])` (pure).

    A real bash result carries the chunk wrapper as `text`
    (`_is_chunk_wrapper`): the head is the one-line `command` (else
    `description`), the body the `output` lines, so the wrapper JSON
    itself never reaches the pane. Any other result heads its first
    text line with the rest behind it, including a single-line JSON
    summary (a small todos verdict). A multi-line JSON object or array
    is no one-line target, so the caller falls back to the summary
    naming the tool instead of printing raw JSON. Subagent verdict
    blobs never reach here: the caller routes `subagent_*` tools to
    the status summary first. With no usable text there is no target,
    so the caller falls back to the `-> tool | outcome` summary.
    """
    text = payload.get("text")
    if not isinstance(text, str):
        return None, []
    try:
        body = json.loads(text)
    except ValueError:
        body = None
    if isinstance(body, dict) and _is_chunk_wrapper(body):
        lines = _body_lines(body.get("output"))
        head = _wrapper_target(body)
        if head is None:
            if not lines:
                return None, []
            head, lines = lines[0], lines[1:]
        return head, lines
    lines = _body_lines(text)
    if not lines:
        return None, []
    if isinstance(body, (dict, list)) and len(lines) > 1:
        return None, []
    return lines[0], lines[1:]


#: Prefix of the result tools whose `text` carries a subagent
#: verdict blob: every `subagent_*` tool reports its verdict as one
#: line of JSON, so every one reads the short status summary below
#: and no JSON brace ever reaches the pane. A prefix, never an exact
#: set: a new `subagent_*` tool summarizes from the day it appears
#: instead of regressing to raw JSON.
_SUBAGENT_TOOL_PREFIX = "subagent_"


def _is_subagent_tool(tool):
    """Whether `tool` names a subagent verdict tool (pure)."""
    return isinstance(tool, str) and tool.startswith(_SUBAGENT_TOOL_PREFIX)


#: Result-body keys naming the short human status of a JSON result
#: body, in lookup order: a subagent verdict blob carries its status
#: under one of these, so the peek reads the status (`accepted`)
#: instead of raw JSON.
_STATUS_KEYS = ("status", "verdict", "outcome", "state", "result", "conclusion", "decision")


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
    body from a tool outside the subagent prefix: only a subagent
    verdict blob reads the short status summary, so other tools keep
    today's rendering and none of their output is hidden. A verdict
    blob that parses as a JSON object or array never reads raw: it
    reads its short status summary (`accepted, count 2`), or nothing
    when it names neither a status nor a count, so the
    `-> tool | outcome` head stands alone instead of raw JSON.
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
    if isinstance(body, (dict, list)):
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
        if isinstance(item, (dict, list)):
            summary = _json_summary(item)
            if summary:
                rows.append(summary)
            continue
        rows.append(one)
    return rows


def _result_kinds(payload):
    """`(kind, text)` rows for one `tool.result` payload (pure).

    The head row carries the tool's own name as its kind and the
    one-line target as its text: the wrapper's `command` (else
    `description`) for a real chunk wrapper, the short status summary
    for a subagent verdict blob, else the first text line; each output
    line follows as its own row, so the peek can fold them under the
    target with a `+N lines` marker and unfold them in full elsewhere.
    A failing outcome still reads `error`, so failures keep their tone.
    A record without `correlation_facts` is a result all the same (a
    background check names no outcome): its kind is `result` and it
    heads its target with its output behind it, so it shows instead of
    vanishing; only a fact-less record with no usable text at all shows
    nothing. A result with no usable text keeps the `-> tool | outcome`
    summary the tail shows.
    """
    facts = _dict(payload.get("correlation_facts"))
    tool = _text(facts.get("tool_name")) or "tool"
    if not facts:
        kind = RESULT
    elif _result_kind(facts.get("outcome")) == ERROR:
        kind = ERROR
    else:
        kind = tool
    if _is_subagent_tool(tool):
        if not facts:
            return []
        outcome = facts.get("outcome") or NO_OUTPUT
        head = (kind, _one_line(f"-> {tool} | {outcome}"))
        return [head] + [(kind, line) for line in _result_body(payload, tool)]
    head, body = _result_target(payload)
    if head is None:
        if not facts:
            return []
        outcome = facts.get("outcome") or NO_OUTPUT
        return [(kind, _one_line(f"-> {tool} | {outcome}"))]
    return [(kind, head)] + [(kind, line) for line in body]


def _kinds_muse(entry):
    """`(kind, text)` rows for one muse `--json` record (pure).

    The run header reads `PROMPT` (the prompt that started the run,
    never the agent's words), text records read `SAYS`, results read
    the tool's own name (or `ERROR` for a failing outcome, with their
    output lines behind the one-line target), and anything else shows
    nothing: roster noise, thinking, usage and future record types
    never split a peek span and never misrender.
    """
    if entry["payload_type"] == "tool.result":
        return _result_kinds(_dict(entry.get("payload")))
    key = _MUSE_TEXT.get(entry["payload_type"])
    if key is None:
        return []
    text = _text(_dict(entry.get("payload")).get(key))
    if text is None:
        return []
    if entry["payload_type"] == "run.lifecycle.started":
        return [(PROMPT, says_line(text))]
    return [(SAYS, says_line(text))]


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
            out.append((SAYS, says_line(item["text"])))
    return out


def render_kinds(line):
    """`(kind, text)` rows for one session line; [] to skip it (pure).

    The peek's structured read: text lines carry their kind (`says`,
    `prompt` for the run header, a tool name, `result`, `error`) and
    a genuinely unparseable line carries `unknown` with the reason as
    its text, so the pane can reserve the `unknown` word for real
    corruption. Blank lines are no record and skip; valid but
    uninteresting records (roster noise, non-assistant messages,
    future types) skip too, so they never split a fragment span.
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
