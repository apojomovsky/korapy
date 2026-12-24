"""The added lines of a unified diff: the one parser every gate reads.

Pure over the diff text. A header is told from content by position, never by
prefix: inside a hunk the first character alone says what a line is, so an
added line whose text starts with `++` (it prints as `+++`) is still an
added line.
"""

import itertools
import re
from typing import NamedTuple, Optional

from korapy import gitrun

#: The start of every git call whose output `added_lines` reads. Past
#: `gitrun.DIFF`, the options undo the config that names the sides or pairs the
#: files another way (`-M` is git's own default, `diff.renames` may differ), and
#: `--text` prints the lines of a file git calls binary (a NUL byte, the
#: `-diff` attribute, a binary driver, `core.bigFileThreshold`) instead of the
#: words "Binary files differ".
DIFF_ARGV = (
    *gitrun.DIFF,
    "-M",
    "--src-prefix=a/",
    "--dst-prefix=b/",
    "--text",
)

#: What makes git call a file binary; UTF-16 text has one beside each ASCII letter.
NUL = "\0"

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


def _numbered(diff):
    """Each added line of `diff` as `(number of its file in the diff, Added)`."""
    number = 0
    path = None
    line = 0
    in_hunk = False
    for raw in gitrun.lines(diff):
        if raw.startswith("diff --git "):
            number, path, line, in_hunk = number + 1, None, 0, False
        elif raw.startswith("@@ "):
            hunk = _HUNK.match(raw)
            line, in_hunk = int(hunk.group(1)) if hunk else 0, True
        elif not in_hunk and raw.startswith("+++ "):
            path = _new_path(raw[4:])
        elif raw.startswith("+"):
            yield number, Added(path, line, raw[1:])
            line += in_hunk
        elif in_hunk and raw[:1] in ("", " "):
            line += 1


def added_lines(diff):
    """Each added line of `diff` as an `Added`, in order, whatever its text.

    A `+` line outside a hunk is yielded too: git never prints one, and a gate
    must not skip what it cannot place.
    """
    return (added for _, added in _numbered(diff))


def added_files(diff):
    """The lines of `added_lines` as one list per file that has any."""
    for _, group in itertools.groupby(_numbered(diff), key=lambda row: row[0]):
        yield [added for _, added in group]


def is_binary(lines):
    """Whether one file's added lines are binary data (an image, an object file).

    They hold a NUL and bytes that are not UTF-8. Either alone is not enough:
    a stray NUL or a legacy encoding must not exempt a text file from a rule.
    """
    return any(NUL in added.text for added in lines) and any(
        gitrun.UNDECODABLE in added.text for added in lines
    )


def text_lines(diff):
    """`added_lines` without the binary files, for a rule about prose or code."""
    for lines in added_files(diff):
        if not is_binary(lines):
            yield from lines


def readings(text):
    """The spellings of `text` a scan for private data tries, in order.

    ASCII in UTF-16 or UTF-32 has NULs between its characters, so a text that
    holds one is also read without them.
    """
    return (text, text.replace(NUL, "")) if NUL in text else (text,)
