"""Ticket 1491: the review low from #875 stays fixed in the redesign spec.

Section 9 keeps T14 as the visual QA pass (#861) and T15 as the switch
(#856) in dependency order (the switch depends on the QA pass), and it
records that #875 renumbered the two rows into that order, so readers
following an outside T14/T15 reference land on the right ticket.
"""

import unittest
from pathlib import Path

from tests.test_web_redesign_lows857 import section
from tests.test_web_redesign_lows875 import (
    issue_map,
    referenced_t_numbers,
    row_order,
)

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "27-web-ui-redesign.md"


class ReviewLows1491(unittest.TestCase):
    def test_t14_is_the_qa_pass_and_t15_is_the_switch(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        issues = issue_map(body)
        self.assertEqual(issues[14], "#861")
        self.assertEqual(issues[15], "#856")

    def test_switch_depends_on_the_qa_pass(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        deps_by_number = dict(row_order(body))
        self.assertIn(14, referenced_t_numbers(deps_by_number[15]))

    def test_breakdown_has_no_duplicate_t_labels(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        numbers = [number for number, _ in row_order(body)]
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_section_9_notes_the_renumber_into_dependency_order(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        self.assertIn("renumbered the two rows into dependency order", body)


if __name__ == "__main__":
    unittest.main()
