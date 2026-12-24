"""The leak guard: private terms never cross from the ops side to the shared side.

The ops root's ``korapy.toml`` lists private terms under ``[private]``: plain
strings in ``terms``, regular expressions in ``patterns``. Everything here is
a pure function over injected terms, so tests pass fakes and the CLI passes
the real host name, home directory and ops root.
"""

import functools
import os
import re
import unicodedata
from typing import NamedTuple

from korapy import addedlines, gitrun, settings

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
    ``body``, ``diff <path>:<line>`` or ``path <path>``."""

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


def printable(text):
    """`text` with a space for each character that does not print (a line
    separator, a control character): a report line stays whole and harmless."""
    return "".join(char if char.isprintable() else " " for char in text)


def _excerpt(line):
    """The matching line, printable, stripped and cut to EXCERPT_LEN characters."""
    return printable(line).strip()[:EXCERPT_LEN]


def _undecodable_spelling(lowered):
    """A regex for a term whose non-ASCII characters may not have decoded.

    One `gitrun.UNDECODABLE` counts as one such character. Several bad bytes
    may decode to a single one, so a miss proves nothing: see `may_hide`.
    """
    return "".join(
        re.escape(char) if char.isascii() else f"[{char}{gitrun.UNDECODABLE}]" for char in lowered
    )


#: UTF-16 as a file holds it, in either byte order.
_UTF16 = ("utf-16-le", "utf-16-be")

#: Two CJK characters are four bytes in UTF-16, often four ordinary letters.
_MIN_UTF16_LEN = 8

#: A regex escape that can name a character outside ASCII.
_NON_ASCII_ESCAPE = re.compile(r"\\(?:x[89a-f]|[uUN]|[23][0-7]{2})", re.IGNORECASE)


def _canonical(text):
    """`text` lowered, each letter in the one spelling (NFC) Unicode gives it."""
    return unicodedata.normalize("NFC", text.lower())


#: The forms a letter with a mark comes in: one character, or a base letter and
#: a combining mark.
_FORMS = ("NFC", "NFD")

#: What respells a line in each form, for a pattern.
_RESPELL = {form: functools.partial(unicodedata.normalize, form) for form in _FORMS}

#: Any escape in a pattern, with the parts that name one character in groups.
_ESCAPE = re.compile(
    r"\\(?:x(.{2})|u(.{4})|U(.{8})|N\{([^}]+)\}|([0-3][0-7]{2})|.)",
    re.DOTALL,
)


def _named_character(escape):
    """The character an escape in a pattern names, else the escape as it is."""
    x, u, long, name, octal = escape.groups()
    if name:
        return unicodedata.lookup(name)
    if octal:
        return chr(int(octal, 8))
    code = x or u or long
    return chr(int(code, 16)) if code else escape.group()


def _names_non_ascii(term):
    """Whether a rule names a character a legacy encoding could hide."""
    if not term.text.isascii():
        return True
    return term.kind == "pattern" and bool(_NON_ASCII_ESCAPE.search(term.text))


def line_forms(term):
    """The Unicode forms to read a line in for a rule, past the line as written.

    None for an ASCII rule: it hits exactly what is written. A plain term is
    compared in NFC. A pattern cannot be respelled, so the line takes the form
    the pattern is written in: in the other one `[^\u00e9]` would match the
    bare letter of a decomposed `\u00e9`. A pattern that mixes them gets both.
    The pattern must be one that compiles.
    """
    if not _names_non_ascii(term):
        return ()
    if term.kind != "pattern":
        return ("NFC",)
    written = _ESCAPE.sub(_named_character, term.text)
    form = "NFD" if any(map(unicodedata.combining, written)) else "NFC"
    return (form,) if unicodedata.is_normalized(form, written) else _FORMS


def may_hide(messages, branch, diff, paths, terms):
    """Whether undecodable bytes in scanned text could hide one of `terms`.

    So can a NUL: in UTF-16, some characters are bytes that decode to others.
    Only text the scan covers counts, so of the diff only the added lines.
    """
    if not any(_names_non_ascii(term) for term in terms):
        return False
    scanned = [message for _, message in messages]
    scanned.append(branch)
    scanned.extend(paths)
    scanned.extend(added.text for added in addedlines.added_lines(diff))
    return any(gitrun.UNDECODABLE in text or addedlines.NUL in text for text in scanned)


def _exact_spellings(text):
    """How a non-ASCII term may read in a binary file, lowered.

    Undecodable bytes are normal there, so none stands for a character. A
    UTF-16 spelling counts only when its bytes decode and are too many to be there
    by chance: `may_hide` refuses the rest.
    """
    spelled = (text, *(unicodedata.normalize(form, text) for form in _FORMS))
    cased = [form for s in spelled for form in (s, s.lower(), s.upper())]
    utf16 = [gitrun.decode(form.encode(codec)) for form in cased for codec in _UTF16]
    sure = [f for f in utf16 if gitrun.UNDECODABLE not in f and len(f) >= _MIN_UTF16_LEN]
    return {form.lower() for form in (*cased, *sure)}


def _exact_span(line, spellings):
    lowered = line.lower()
    hits = ((lowered.find(form), len(form)) for form in spellings)
    return next(((start, start + size) for start, size in hits if start >= 0), None)


def _compile(terms, *, binary=False):
    """Each term as a ``(term, matcher, respellings)`` triple.

    The matcher maps a line to a ``(start, end)`` span or None. The respellings
    are the functions whose result it tries on a line that misses as it is;
    an ASCII rule has none, so it hits exactly what is written. The one place
    that compiles patterns. `binary` is for text where bytes that are not UTF-8
    are normal: a binary file, a message as stored."""
    compiled = []
    for term in terms:
        respellings = tuple(_canonical for _ in line_forms(term))
        if term.kind == "pattern":
            regex = re.compile(term.text, re.IGNORECASE)
            respellings = tuple(_RESPELL[form] for form in line_forms(term))
            matcher = functools.partial(_pattern_span, regex=regex)
        elif not term.text.isascii() and binary:
            forms = _exact_spellings(term.text)
            matcher = functools.partial(_exact_span, spellings=forms)
        elif not term.text.isascii():
            regex = re.compile(_undecodable_spelling(_canonical(term.text)))
            matcher = functools.partial(_lowered_span, regex=regex)
        else:
            matcher = functools.partial(_substr, lowered=term.text.lower())
        compiled.append((term, matcher, respellings))
    return compiled


def _first_hit(matcher, readings):
    return next((hit for hit in map(matcher, readings) if hit is not None), None)


def _line_matches(line, compiled):
    """The first hit of each term on one line, or nothing.

    A hit counts its column in the reading that holds it.
    """
    out = []
    readings = addedlines.readings(line)
    respelled = {}
    for term, matcher, respellings in compiled:
        hit = _first_hit(matcher, readings)
        if hit is None and respellings and not line.isascii():
            for respell in respellings:
                if respell not in respelled:
                    respelled[respell] = tuple(map(respell, readings))
                hit = hit or _first_hit(matcher, respelled[respell])
        if hit is not None:
            out.append((term, hit[0]))
    return out


def scan(text, terms, *, binary=False):
    """The first hit of each term on each line of `text` (pure).

    `binary` as in `_compile`.
    """
    compiled = _compile(terms, binary=binary)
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


def _lowered_span(line, regex):
    hit = regex.search(line.lower())
    return hit.span() if hit is not None else None


def _substr(line, lowered):
    start = line.lower().find(lowered)
    return (start, start + len(lowered)) if start >= 0 else None


def _message_findings(commits, terms, *, binary):
    return [
        Finding(match.term, f"commit {sha[:8]}", match.line, match.column, match.excerpt)
        for sha, message in commits
        for match in scan(message, terms, binary=binary)
    ]


def check_messages(commits, terms, stored=()):
    """Scan each ``(sha, message)`` pair; `where` is ``commit <sha8>``.

    `stored` holds more pairs: messages as their bytes read, whatever encoding
    the commit names. There a bad byte is normal and stands for no letter. A
    term both readings show on the same line is one finding.
    """
    found = _message_findings(commits, terms, binary=False)
    known = {(hit.where, hit.term, hit.line) for hit in found}
    found.extend(
        hit
        for hit in _message_findings(stored, terms, binary=True)
        if (hit.where, hit.term, hit.line) not in known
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


def check_diff(unified, terms):
    """Scan the added lines of a unified diff (pure); `where` is ``diff <path>:<line>``."""
    rules = {binary: _compile(terms, binary=binary) for binary in (False, True)}
    found = []
    for lines in addedlines.added_files(unified):
        compiled = rules[addedlines.is_binary(lines)]
        for added in lines:
            for term, start in _line_matches(added.text, compiled):
                where, excerpt = f"diff {added.where}", _excerpt(added.text)
                found.append(Finding(term, where, added.line, start + 1, excerpt))
    return found


def check_paths(paths, terms):
    """Scan each path a range adds; `where` is ``path <path>``.

    A path is one text even when it holds a newline, so a term is looked for in
    the whole of it, separators included. The line is always 1.
    """
    compiled = _compile(terms)
    return [
        Finding(term, f"path {printable(path)}", 1, start + 1, _excerpt(path))
        for path in paths
        for term, start in _line_matches(path, compiled)
    ]


def guard_text(text, terms):
    """Scan `text`, raising LeakError (exit 1) on the first anything found.

    This is the function tracker writes will call before posting.
    """
    found = scan(text, terms)
    if found:
        raise LeakError(found)
    return found
