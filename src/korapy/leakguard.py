"""The leak guard: private terms never cross from the ops side to the shared side.

The ops root's ``korapy.toml`` lists private terms under ``[private]``: plain
strings in ``terms``, regular expressions in ``patterns``. Everything here is
a pure function over injected terms, so tests pass fakes and the CLI passes
the real host name, home directory and ops root.
"""

import os
import re
from typing import NamedTuple

from korapy import gitrun, settings

#: A term's source for a configured entry.
CONFIG_SOURCE = "korapy.toml"

#: A built-in shorter than this is ignored: a one-letter host name must not
#: match everything.
MIN_BUILTIN_LEN = 4

#: The excerpt is the matching line, stripped and cut to this many characters.
EXCERPT_LEN = 80


class Term(NamedTuple):
    """One private rule: a plain ``term`` or a ``pattern`` regex.

    ``source`` says where it came from: ``korapy.toml``, or one of the
    built-ins.
    """

    kind: str
    text: str
    source: str


class Match(NamedTuple):
    """A term hit: the term, the 1-based line and column, and the excerpt."""

    term: Term
    line: int
    column: int
    excerpt: str


class Finding(NamedTuple):
    """A match plus where it was found: ``commit <sha8>``, ``branch``,
    ``body`` or ``diff <path>:<line>``."""

    term: Term
    where: str
    line: int
    column: int
    excerpt: str


class LeakError(Exception):
    """``guard_text`` found private terms (exit 1). The tracker adapter
    refuses the write when this reaches it."""

    exit_code = 1

    def __init__(self, findings):
        super().__init__(f"{len(findings)} private term(s) found")
        self.findings = list(findings)


def terms(ops_root, *, host, home, ops_name):
    """The configured terms plus the built-ins korapy always adds.

    The built-ins are the ops repository's own directory name, the absolute
    ops root path, the machine host name and the user's home directory path;
    they come in through arguments so tests inject fakes. With no ops root
    only the clone-independent built-ins (host and home) apply. A thin
    wrapper over `terms_from_table`: the table form holds the only
    configured-terms resolution.
    """
    if not ops_root:
        return terms_from_table(
            {},
            None,
            host=host,
            home=home,
            ops_name=ops_name,
            project_name=settings.PROJECT_FILE,
        )
    return terms_from_table(
        settings.read_project(ops_root),
        ops_root,
        host=host,
        home=home,
        ops_name=ops_name,
        project_name=settings.project_path(ops_root),
    )


def terms_from_table(table, ops_root, *, host, home, ops_name, project_name):
    """The configured terms plus the built-ins, from one pre-read table.

    `table` is the `read_project` result the caller already holds, so a
    gate that parsed the file once never reads it again for the leak
    terms; `project_name` names the file in errors and is required, so
    every error names the file the caller parsed. With no table the
    configured terms are empty and only the clone-independent built-ins
    (host and home) apply.
    """
    configured = settings.private_from_table(table or {}, project_name)
    return _with_builtins(configured, ops_root, host=host, home=home, ops_name=ops_name)


def _with_builtins(configured, ops_root, *, host, home, ops_name):
    """Configured terms plus the built-ins korapy always adds."""
    found = [Term("term", text, CONFIG_SOURCE) for text in configured.terms]
    found.extend(Term("pattern", text, CONFIG_SOURCE) for text in configured.patterns)
    candidates = [
        (ops_name, "ops directory name"),
        (os.path.abspath(ops_root), "ops root path") if ops_root else None,
        (host, "host name"),
        (home, "home directory"),
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        text, source = candidate
        if text and len(text) >= MIN_BUILTIN_LEN:
            found.append(Term("term", text, source))
    return found


def _excerpt(line):
    """The matching line, stripped and cut to EXCERPT_LEN characters.

    A line separator inside it prints as a space: a report line stays whole.
    """
    return " ".join(line.splitlines()).strip()[:EXCERPT_LEN]


def _undecodable_spelling(lowered):
    """A regex for a term whose non-ASCII characters may not have decoded.

    One `gitrun.UNDECODABLE` counts as one such character. Several bad bytes
    may decode to a single one, so a miss proves nothing: see `may_hide`.
    """
    return "".join(
        re.escape(char) if char.isascii() else f"[{char}{gitrun.UNDECODABLE}]" for char in lowered
    )


#: A regex escape that can name a character outside ASCII.
_NON_ASCII_ESCAPE = re.compile(r"\\(?:x[89a-f]|[uUN]|[23][0-7]{2})", re.IGNORECASE)


def _names_non_ascii(term):
    """Whether a rule names a character a legacy encoding could hide."""
    if not term.text.isascii():
        return True
    return term.kind == "pattern" and bool(_NON_ASCII_ESCAPE.search(term.text))


def may_hide(messages, branch, diff, terms):
    """Whether undecodable bytes in scanned text could hide one of `terms`.

    Only text the scan covers counts, so of the diff only the added lines.
    """
    if not any(_names_non_ascii(term) for term in terms):
        return False
    scanned = [message for _, message in messages]
    scanned.append(branch)
    scanned.extend(content for _, _, content in _added_lines(diff))
    return any(gitrun.UNDECODABLE in text for text in scanned)


def _compile(terms):
    """Each term as a ``(term, matcher)`` pair; the matcher maps a line to a
    ``(start, end)`` span or None. The one place that compiles patterns."""
    compiled = []
    for term in terms:
        if term.kind == "pattern":
            regex = re.compile(term.text, re.IGNORECASE)
            compiled.append((term, lambda line, regex=regex: _pattern_span(line, regex)))
        elif not term.text.isascii():
            regex = re.compile(_undecodable_spelling(term.text.lower()))
            compiled.append((term, lambda line, regex=regex: _span(regex.search(line.lower()))))
        else:
            lowered = term.text.lower()
            compiled.append((term, lambda line, lowered=lowered: _substr(line, lowered)))
    return compiled


def _line_matches(line, compiled):
    """The first hit of each term on one line, or nothing."""
    out = []
    for term, matcher in compiled:
        hit = matcher(line)
        if hit is not None:
            start, _ = hit
            out.append((term, start))
    return out


def scan(text, terms):
    """The first hit of each term on each line of `text` (pure)."""
    compiled = _compile(terms)
    found = []
    for number, line in enumerate(gitrun.lines(text), 1):
        for term, start in _line_matches(line, compiled):
            found.append(Match(term, number, start + 1, _excerpt(line)))
    return found


def _pattern_span(line, regex):
    """The first hit of `regex` on the line, else on a piece of it.

    An anchor also matches beside a form feed, a CR or another separator that
    git keeps inside the line: a reader sees a line edge there.
    """
    hit = regex.search(line)
    if hit is not None:
        return hit.span()
    offset = 0
    for piece, whole in zip(line.splitlines(), line.splitlines(keepends=True), strict=True):
        hit = regex.search(piece)
        if hit is not None:
            return offset + hit.start(), offset + hit.end()
        offset += len(whole)
    return None


def _span(match):
    return match.span() if match is not None else None


def _substr(line, lowered):
    start = line.lower().find(lowered)
    return (start, start + len(lowered)) if start >= 0 else None


def check_messages(commits, terms):
    """Scan each ``(sha, message)`` pair; `where` is ``commit <sha8>``."""
    found = []
    for sha, message in commits:
        for match in scan(message, terms):
            found.append(
                Finding(match.term, f"commit {sha[:8]}", match.line, match.column, match.excerpt)
            )
    return found


def check_branch(name, terms):
    """Scan a branch name; `where` is ``branch``."""
    return [
        Finding(match.term, "branch", match.line, match.column, match.excerpt)
        for match in scan(name, terms)
    ]


def check_body(text, terms):
    """Scan a PR body; `where` is ``body``."""
    return [
        Finding(match.term, "body", match.line, match.column, match.excerpt)
        for match in scan(text, terms)
    ]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _diff_path(marker):
    path = marker.strip().split("\t")[0]
    if path.startswith("b/"):
        return path[2:]
    return path


def _added_lines(unified):
    """Each added line of a unified diff as ``(path, line number, content)``.

    Only ``+`` lines inside a hunk count: context, removed lines and the
    ``---``/``+++`` headers never do. Headers are recognized by position
    (outside a hunk), never by prefix, so added content starting with ``++``
    still counts. Paths and lines are in new-file coordinates.
    """
    path = None
    lineno = 0
    in_hunk = False
    for raw in gitrun.lines(unified):
        if raw.startswith("diff --git "):
            in_hunk = False
            path = None
        elif raw.startswith("@@ "):
            hit = _HUNK.match(raw)
            lineno = int(hit.group(1)) if hit else 0
            in_hunk = True
        elif not in_hunk:
            if raw.startswith("+++ "):
                path = _diff_path(raw[4:])
        elif raw.startswith("+"):
            yield (path if path is not None else "unknown"), lineno, raw[1:]
            lineno += 1
        elif raw.startswith(" "):
            lineno += 1


def check_diff(unified, terms):
    """Scan the added lines of a unified diff (pure); `where` is ``diff <path>:<line>``."""
    compiled = _compile(terms)
    found = []
    for path, lineno, content in _added_lines(unified):
        for term, start in _line_matches(content, compiled):
            found.append(
                Finding(term, f"diff {path}:{lineno}", lineno, start + 1, _excerpt(content))
            )
    return found


def guard_text(text, terms):
    """Scan `text`, raising LeakError (exit 1) on the first anything found.

    This is the function tracker writes will call before posting.
    """
    found = scan(text, terms)
    if found:
        raise LeakError(found)
    return found
