"""Ticket 1993: the review lows from #1826 stay fixed.

The #1826 review left three lows, none blocking:

- Low 1: the OSC 11 stash mechanism (``OscRead.stashed``,
  ``theme::osc11_continues``, replay in the event loop) is present,
  and the combining-marks branch touches nothing there;
- Low 2: the ``nearest_256`` dead resolver is absent;
- Low 3 (plus the round-1 NORMAL fifth site): ``fold_detail`` counts
  combining marks as zero columns, and no per-char ``.max(1)`` width
  count remains in ``tui/src``.

Offline: source reads over the committed ``tui`` and ``src`` files
only. No ``gh``, no network beyond loopback, no real state dirs.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TUI = ROOT / "tui"
SRC = ROOT / "src"
TUI_SRC = TUI / "src"
MAIN_RS = TUI_SRC / "main.rs"
THEME_RS = TUI_SRC / "theme.rs"
LOGTAB_RS = TUI_SRC / "logtab.rs"

WIDTH_CALL = re.compile(r"display_width\s*\(|UnicodeWidth(?:Char|Str)\s*::\s*width\s*\(")
CHAINED_MAX_ONE = re.compile(
    r"(?:\s*\.\s*[a-zA-Z_][a-zA-Z0-9_]*\s*(?:\([^;{}]*\))?)*\s*\.\s*max\s*\(\s*1\s*\)"
)


def _chain_after_call(text: str, open_paren: int) -> str:
    """The method chain after a call's closing paren, statement-bound.

    Walks the call's balanced parens from ``open_paren``, then reads
    to the next ``;``, ``{`` or ``}`` so a ``while`` condition never
    leaks its body's own ``.max(1)`` guard into the slice.
    """
    depth = 0
    index = open_paren
    while index < len(text):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                break
        index += 1
    after = text[index + 1 :]
    end = len(after)
    for stop in (";", "{", "}"):
        at = after.find(stop)
        if at != -1:
            end = min(end, at)
    return after[:end]


def per_char_width_floor_offenses(text: str) -> list[str]:
    """Width calls floored at one column through a chained ``.max(1)``.

    Each ``display_width`` or ``UnicodeWidth*::width`` call whose
    method chain ends in ``.max(1)`` over-counts a combining mark (or
    an empty string) as one column, the exact bug #1826 fixed in
    ``fold_detail``. Whole-width guards
    (``popup_width(..).saturating_sub(2).max(1)``), count guards
    (``widths.len().max(1)``) and timer guards
    (``retry_in_s.max(1)``) name no width call, so they stay clean.

    Blind spot, named so the next reader does not have to find it: a
    floor applied two statements later (``let w = width(ch); ...`` on
    one line and ``w.max(1)`` on another) names no width call in its
    own chain and is not picked up here. A trait-method spelling
    (``ch.width()``) names no qualified path and is not picked up
    either; no such call site exists in ``tui/src`` today.
    """
    offenses = []
    for match in WIDTH_CALL.finditer(text):
        chain = _chain_after_call(text, match.end() - 1)
        if CHAINED_MAX_ONE.match(chain):
            line = text.count("\n", 0, match.start()) + 1
            offenses.append(f"line {line}: {match.group(0)}...max(1)")
    return offenses


def symbol_hit_lines(text: str, symbol: str) -> list[int]:
    """Line numbers (1-based) naming ``symbol`` outside a comment."""
    hits = []
    for number, line in enumerate(text.splitlines(), start=1):
        if line.strip().startswith("//"):
            continue
        if symbol in line:
            hits.append(number)
    return hits


def stash_pieces(main_text: str, theme_text: str) -> dict[str, bool]:
    """Whether each review-named stash piece is present."""
    return {
        "field": "stashed: Vec<u8>," in main_text,
        "decider": "pub fn osc11_continues" in theme_text,
        "replay": "read.stashed" in main_text and "fn stashed_keys" in main_text,
    }


def logtab_touches_stash(text: str) -> bool:
    """Whether the fold file references the stash mechanism."""
    return any(token in text for token in ("stashed", "osc11", "OscRead", "OSC 11"))


class StashMechanismUntouched(unittest.TestCase):
    """Low 1: the stash path stands, and the fold fix stays out of it."""

    def test_the_stash_pieces_are_present(self):
        pieces = stash_pieces(
            MAIN_RS.read_text(encoding="utf-8"), THEME_RS.read_text(encoding="utf-8")
        )
        self.assertTrue(all(pieces.values()), f"a stash piece went missing: {pieces}")

    def test_the_fold_file_touches_nothing_there(self):
        self.assertFalse(
            logtab_touches_stash(LOGTAB_RS.read_text(encoding="utf-8")),
            "the combining fix reached into the stash path",
        )

    def test_a_dropped_field_stales_the_pin(self):
        """The ticket's failing scenario: the field leaves the struct."""
        main_text = MAIN_RS.read_text(encoding="utf-8")
        stale = main_text.replace("stashed: Vec<u8>,", "reply: Option<String>,")
        pieces = stash_pieces(stale, THEME_RS.read_text(encoding="utf-8"))
        self.assertFalse(all(pieces.values()))

    def test_a_fold_file_reaching_into_stash_stales_the_pin(self):
        """The ticket's failing scenario: logtab starts naming stash."""
        text = LOGTAB_RS.read_text(encoding="utf-8")
        self.assertTrue(logtab_touches_stash(text + "\n// uses stashed\n"))


class DeadResolverStaysGone(unittest.TestCase):
    """Low 2: the ``nearest_256`` dead resolver stays absent.

    It lived in ``tui/src/theme.rs`` until #1552 removed it. Prose
    may cite it as history, so the pin scans the code trees only.
    """

    def test_no_code_names_the_dead_resolver(self):
        hits = []
        for base in (TUI, SRC):
            for path in sorted(base.rglob("*.rs")):
                for number in symbol_hit_lines(path.read_text(encoding="utf-8"), "nearest_256"):
                    hits.append(f"{path.relative_to(ROOT)}:{number}")
        self.assertEqual(hits, [])

    def test_a_reintroduced_resolver_stales_the_pin(self):
        """The ticket's failing scenario: the symbol comes back."""
        self.assertEqual(symbol_hit_lines("pub fn nearest_256(hex: &str)", "nearest_256"), [1])
        self.assertEqual(symbol_hit_lines("let x = 1;\n", "nearest_256"), [])
        self.assertEqual(symbol_hit_lines("// nearest_256 was removed\n", "nearest_256"), [])


class CombiningWidthNeverFlooredAtOne(unittest.TestCase):
    """Low 3: no per-char width count floors at one column.

    ``fold_detail`` measures the word with ``display_width`` (marks
    count zero) and must cut with the same ruler; a ``.max(1)`` on
    the cut loop over-counts each mark, so rows under-fill and a mark
    strands at the next row's start.
    """

    def test_no_width_call_is_floored_in_tui_src(self):
        offenses = []
        for path in sorted(TUI_SRC.rglob("*.rs")):
            for stmt in per_char_width_floor_offenses(path.read_text(encoding="utf-8")):
                offenses.append(f"{path.name}: {stmt}")
        self.assertEqual(offenses, [])

    def test_the_old_fold_spelling_is_an_offense(self):
        """The ticket's failing scenario: the pre-#1826 cut returns."""
        old = "let cell = crate::table::display_width(&ch.to_string()).max(1);"
        self.assertEqual(len(per_char_width_floor_offenses(old)), 1)

    def test_a_split_chain_is_an_offense(self):
        """The ticket's failing scenario: the floor hides one line down."""
        old = "let cell = UnicodeWidthChar::width(ch)\n    .unwrap_or(0)\n    .max(1);"
        self.assertEqual(len(per_char_width_floor_offenses(old)), 1)

    def test_the_fixed_sites_and_guards_stay_clean(self):
        clean = [
            "let cell = UnicodeWidthChar::width(ch).unwrap_or(0);",
            "taken += unicode_width::UnicodeWidthChar::width(ch).unwrap_or(0);",
            "let cells: usize = word.graphemes(true).map(UnicodeWidthStr::width).sum();",
            "let inner = popup::popup_width(term_w).saturating_sub(2).max(1);",
            "let mids = vec![mid; widths.len().max(1)];",
            "app.retry_in_s.max(1),",
            "let width = (width as usize).max(1);",
            "let per = rows.len().div_ceil(cols).max(1);",
        ]
        for snippet in clean:
            with self.subTest(snippet=snippet):
                self.assertEqual(per_char_width_floor_offenses(snippet), [])


if __name__ == "__main__":
    unittest.main()
