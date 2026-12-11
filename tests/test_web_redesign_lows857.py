"""Ticket 857: the review lows from #840 stay fixed in the redesign spec.

Section 5 of `docs/27-web-ui-redesign.md` names every view mockup, the
deep-link list states the cross-repo rule, the verdict rule covers
partial data, section 7 names the contrast gate, and section 8 gives
the `/next` alias removal an owner.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "27-web-ui-redesign.md"


def section(text, number):
    """The markdown of the `## <number>.` section of the spec."""
    matches = list(re.finditer(r"^## \d+\. ", text, re.M))
    wanted = None
    for index, match in enumerate(matches):
        if match.group(0) == f"## {number}. ":
            wanted = index
            break
    if wanted is None:
        raise AssertionError(f"section {number} is missing from the spec")
    start = matches[wanted].start()
    end = matches[wanted + 1].start() if wanted + 1 < len(matches) else len(text)
    return text[start:end]


class ReviewLows857(unittest.TestCase):
    def test_log_view_has_a_baseline_in_section_5(self):
        body = section(SPEC.read_text(encoding="utf-8"), 5)
        self.assertIn("Log has no dedicated page mockup", body)

    def test_bare_number_deep_link_lists_candidates(self):
        body = section(SPEC.read_text(encoding="utf-8"), 3)
        self.assertIn("instead of guessing, as the palette does", body)

    def test_verdict_marks_partial_data(self):
        body = section(SPEC.read_text(encoding="utf-8"), 3)
        self.assertIn("verdict partial", body)

    def test_section_7_names_the_contrast_gate(self):
        body = section(SPEC.read_text(encoding="utf-8"), 7)
        self.assertIn("test_contrast_over_shipped_tokens_meets_wcag_aa", body)

    def test_next_alias_removal_has_an_owner(self):
        body = section(SPEC.read_text(encoding="utf-8"), 8)
        self.assertIn("alias-removal follow-up (#1383)", body)
        self.assertIn("owns removing it", body)


if __name__ == "__main__":
    unittest.main()
