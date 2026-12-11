"""Ticket 2139: the overlay tier reads the one width fact.

The #1405 review left one low: ``overlay_width`` in ``tui/src/home.rs``
re-spelled the overlay tier as ``(80..120).contains(&width)`` while
``ledger.rs`` documents ``WIDE_WIDTH`` as one fact for every 120-column
rule and the pair layout keys on ``width >= 80``. If either bound
moves, the overlay tier silently disagrees with the layout it windows.
The fix derives the tier (``width >= 80 && !wide_columns(width)``),
so this pin fails on any range literal restating the tier inside
``overlay_width`` and on a body that stops naming ``wide_columns``.

Offline: source reads over the committed ``tui`` files only. No ``gh``,
no network beyond loopback, no real state dirs.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME_RS = ROOT / "tui" / "src" / "home.rs"

FN_HEAD = re.compile(r"fn\s+overlay_width\s*\(\s*width\s*:\s*usize\s*\)\s*->\s*bool\s*\{")
RANGE = re.compile(r"(\d+)\s*\.\.\s*\=?\s*(\d+)")
TIER_LO = {79, 80}
TIER_HI = {119, 120}


def overlay_width_body(text: str) -> str:
    """The ``overlay_width`` body, braces balanced from its head."""
    match = FN_HEAD.search(text)
    if match is None:
        raise AssertionError("overlay_width is gone from tui/src/home.rs")
    depth = 0
    for index in range(match.end() - 1, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[match.end() : index]
    raise AssertionError("overlay_width never closes in tui/src/home.rs")


def tier_second_spellings(body: str) -> list[str]:
    """Range literals restating the 80 to 120 tier."""
    return [
        f"{low}..{high}"
        for low, high in (map(int, m) for m in RANGE.findall(body))
        if low in TIER_LO and high in TIER_HI
    ]


class OverlayTierReadsTheOneFact(unittest.TestCase):
    """The low: no second spelling of the overlay tier."""

    def test_no_range_restates_the_tier(self):
        self.assertEqual(
            tier_second_spellings(overlay_width_body(HOME_RS.read_text(encoding="utf-8"))), []
        )

    def test_the_tier_derives_the_wide_rule(self):
        self.assertIn("wide_columns", overlay_width_body(HOME_RS.read_text(encoding="utf-8")))

    def test_the_old_spelling_is_an_offense(self):
        """The ticket's failing scenario: the bounds come back."""
        old = "    (80..120).contains(&width)\n"
        self.assertEqual(tier_second_spellings(old), ["80..120"])
        self.assertNotIn("wide_columns", old)

    def test_the_fixed_spelling_is_clean(self):
        """The ticket's fix: the floor stays, the ceiling derives."""
        fixed = "    width >= 80 && !crate::ledger::wide_columns(width)\n"
        self.assertEqual(tier_second_spellings(fixed), [])
        self.assertIn("wide_columns", fixed)


if __name__ == "__main__":
    unittest.main()
