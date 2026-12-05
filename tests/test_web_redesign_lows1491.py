"""Ticket 1491: the review low from #875 stays fixed in the redesign spec.

Section 9 keeps T14 as the visual QA pass (#861) and T15 as the switch
(#856) in dependency order (the switch depends on the QA pass), and it
records that #875 renumbered the two rows into that order, so readers
following an outside T14/T15 reference land on the right ticket.
"""

import re
import unittest
from pathlib import Path

from tests.test_web_redesign_lows857 import section

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "27-web-ui-redesign.md"

ROW_RE = re.compile(r"^\| (T\d+) \((#\d+)\) \|", re.M)
RANGE_RE = re.compile(r"T(\d+) to T(\d+)")


def row_map(text):
    """The `{t_label: (issue_ref, deps_cell)}` entries of the section 9 table."""
    rows = {}
    for match in ROW_RE.finditer(text):
        line = text[match.start() : text.index("\n", match.start())]
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        rows[match.group(1)] = (match.group(2), cells[2])
    return rows


def referenced_t_numbers(deps):
    """Every T number a Depends cell names, with `TX to TY` ranges expanded."""

    def expand(match):
        first, last = int(match.group(1)), int(match.group(2))
        return " ".join(f"T{n}" for n in range(first, last + 1))

    return re.findall(r"T\d+", RANGE_RE.sub(expand, deps))


class ReviewLows1491(unittest.TestCase):
    def test_t14_is_the_qa_pass_and_t15_is_the_switch(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        rows = row_map(body)
        self.assertEqual(rows["T14"][0], "#861")
        self.assertEqual(rows["T15"][0], "#856")

    def test_switch_depends_on_the_qa_pass(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        rows = row_map(body)
        self.assertIn("T14", referenced_t_numbers(rows["T15"][1]))

    def test_breakdown_has_no_duplicate_t_labels(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        labels = [match.group(1) for match in ROW_RE.finditer(body)]
        self.assertEqual(len(labels), len(set(labels)))

    def test_section_9_notes_the_renumber_into_dependency_order(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        self.assertIn("renumbered the two rows into dependency order", body)


if __name__ == "__main__":
    unittest.main()
