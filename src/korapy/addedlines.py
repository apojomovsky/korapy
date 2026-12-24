"""The added lines of a unified diff: the one parser every gate reads.

Pure over the diff text. A header is told from content by position, never by
prefix: inside a hunk the first character alone says what a line is, so an
added line whose text starts with `++` (it prints as `+++`) is still an
added line.
"""

import re
from typing import NamedTuple, Optional

from korapy import gitrun

#: The start of every git call whose output `added_lines` reads. The options
#: undo the user's config that would hide, convert, colour or rename lines.
DIFF_ARGV = (
    "diff",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--no-relative",
    "--src-prefix=a/",
    "--dst-prefix=b/",
)

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_ESCAPE = re.compile(rb"\\(?:([0-3][0-7]{2})|(.))")


class Added(NamedTuple):
    """One added line: its file, its 1-based line there, and its text.

    `path` is None when no header named the file, and `line` is 0 when no
    hunk placed the line. The path is for a report, never to be acted on.
    """

    path: Optional[str]
    line: int
    text: str

    @property
    def where(self):
        """`<path>:<line>` for a report."""
        return f"{'unknown' if self.path is None else self.path}:{self.line}"


def _unescape(match):
    octal, char = match.groups()
    if octal and int(octal, 8) >= 0x80:
        return bytes([int(octal, 8)])
    return char if char in (b'"', b"\\") else match.group(0)


def _new_path(marker):
    """The path a `+++` header names, or None for a deleted file.

    Git ends a name that holds a space with a tab, and quotes one that holds
    a special character. A control character stays escaped, so a report line
    stays whole.
    """
    name = marker.split("\t")[0]
    if name == "/dev/null":
        return None
    if len(name) > 1 and name[0] == name[-1] == '"':
        raw = name[1:-1].encode("utf-8", "surrogateescape")
        name = _ESCAPE.sub(_unescape, raw).decode("utf-8", "replace")
    return name.removeprefix("b/")


def added_lines(diff):
    """Each added line of `diff` as an `Added`, in order, whatever its text.

    A `+` line outside a hunk is yielded too: git never prints one, and a gate
    must not skip what it cannot place.
    """
    path = None
    line = 0
    in_hunk = False
    for raw in gitrun.lines(diff):
        if raw.startswith("diff --git "):
            path, line, in_hunk = None, 0, False
        elif raw.startswith("@@ "):
            hunk = _HUNK.match(raw)
            line, in_hunk = int(hunk.group(1)) if hunk else 0, True
        elif not in_hunk and raw.startswith("+++ "):
            path = _new_path(raw[4:])
        elif raw.startswith("+"):
            yield Added(path, line, raw[1:])
            line += in_hunk
        elif in_hunk and raw[:1] in ("", " "):
            line += 1
