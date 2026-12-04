"""The shared Options-block parser: one fact, one place.

A ticket waiting on a human carries an ``Options:`` block: a line
reading ``Options:`` (case-insensitive) followed by numbered options
(``1.`` or ``1)``) up to the first blank or non-option line, like the
decision protocol writes them. Every reader of that block goes through
here: the needs-you section (the snapshot's options field) counts
through it, and ``korapy answer`` chooses through it, so the two never
disagree on what counts as an option.

``parse_options`` returns the option texts in order, or None when there
is no block. ``recommended`` reports whether any option line carries a
``(recommended)`` marker. ``clean_text`` is the one cleaner for hostile
text: the chosen option verbatim and the maintainer's free-text note
both ride through it, so a pasted newline or control run reads the
same way whichever flag carried it.
"""

import re as _re

#: The block header: a line reading `Options:`, case-insensitive.
_HEADER = _re.compile(r"^\s*options\s*:\s*$", _re.IGNORECASE)

#: An option line: `1.` or `1)` plus non-blank text. Group 1 is the text.
_LINE = _re.compile(r"^\s*\d+[.)]\s+(\S.*)$")

#: The recommended marker, anywhere on an option line.
_RECOMMENDED = _re.compile(r"\(recommended\)", _re.IGNORECASE)

#: A trailing recommended marker, stripped from the displayed text.
_TRAILING_RECOMMENDED = _re.compile(r"\s*\(recommended\)\s*$", _re.IGNORECASE)


def clean_text(text):
    """One line of hostile text, cleaned. Pure.

    Whitespace runs (newlines, tabs, repeats) collapse to one space
    and the ends strip, so a pasted multi-line note and an option
    carrying stray spacing read the same way. Anything non-string or
    blank reads as ``""``.
    """
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def _option_text(line):
    """The display text of one option line: marker stripped, cleaned."""
    match = _LINE.match(line)
    if match is None:
        return None
    text = _TRAILING_RECOMMENDED.sub("", match.group(1))
    cleaned = clean_text(text)
    return cleaned if cleaned else clean_text(match.group(1))


def parse_options(body):
    """The Options-block option texts in order, or None. Pure.

    The header is a line reading ``Options:`` (case-insensitive); the
    options are the numbered lines (``1.`` or ``1)``) that follow it up
    to the first blank or non-option line. A header with no option
    lines, or no header at all, reads None, never an empty decision.
    """
    if not isinstance(body, str) or not body:
        return None
    found = None
    for line in body.splitlines():
        if found is None:
            if _HEADER.match(line):
                found = []
            continue
        text = _option_text(line)
        if text is None:
            break
        found.append(text)
    if not found:
        return None
    return found


def recommended(body):
    """Whether any Options-block option line carries ``(recommended)``."""
    if not isinstance(body, str) or not body:
        return False
    found = False
    for line in body.splitlines():
        if not found:
            if _HEADER.match(line):
                found = True
            continue
        if _LINE.match(line) is None or not line.strip():
            break
        if _RECOMMENDED.search(line):
            return True
    return False


def find_options(body, comments=()):
    """The first Options block in the body or the comments. Pure.

    The ticket body wins; when it carries no block, the comments read
    oldest first and the first block among them wins. Returns
    ``(source, options)`` with source ``"body"`` or ``"comment"``, or
    None when neither carries a block.
    """
    options = parse_options(body)
    if options is not None:
        return ("body", options)
    for comment in comments or ():
        options = parse_options(comment)
        if options is not None:
            return ("comment", options)
    return None
