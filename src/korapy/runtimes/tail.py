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
