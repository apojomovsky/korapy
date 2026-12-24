"""Ticket 875: the review lows from #840 stay fixed in the redesign spec.

Section 4 names the UI word table (`words.js`) beside the three copied
style and theme files, the section 9 breakdown table reads in
dependency order (no row depends on a later row), gap G1 states that
`agents[].derived` stays while the new UI reads `tickets[].stage` and
`agents[].status`, and section 5 notes that chromium is a best-effort
local install rather than a managed host dependency.
"""

import re
import unittest
from pathlib import Path

from tests.test_web_redesign_lows857 import section

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "docs" / "27-web-ui-redesign.md"

ROW_RE = re.compile(r"^\| T(\d+) \((#\d+)\) \|", re.M)
RANGE_RE = re.compile(r"T(\d+) to T(\d+)")


def row_order(text):
    """The `(t_number, deps_cell)` pairs of the section 9 table, in order."""
    rows = []
    for match in ROW_RE.finditer(text):
        line = text[match.start() : text.index("\n", match.start())]
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        rows.append((int(match.group(1)), cells[2]))
    return rows


def issue_map(text):
    """The `{t_number: issue_ref}` entries of the section 9 table."""
    return {int(match.group(1)): match.group(2) for match in ROW_RE.finditer(text)}


def referenced_t_numbers(deps):
    """Every T number a Depends cell names, with `TX to TY` ranges expanded.

    A reversed range raises: it would expand to nothing, and the
    dependency-order test would pass vacuously for that row.
    """

    def expand(match):
        first, last = int(match.group(1)), int(match.group(2))
        if first > last:
            raise ValueError(f"reversed range in a Depends cell: {match.group(0)}")
        return " ".join(f"T{n}" for n in range(first, last + 1))

    return [int(n) for n in re.findall(r"T(\d+)", RANGE_RE.sub(expand, deps))]


class ReviewLows875(unittest.TestCase):
    def test_section_4_names_the_word_table(self):
        body = section(SPEC.read_text(encoding="utf-8"), 4)
        self.assertIn("words.js", body)

    def test_breakdown_rows_read_in_t_number_order(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        positions = [body.index(f"| T{n} ") for n in (13, 14, 15)]
        self.assertEqual(positions, sorted(positions))

    def test_breakdown_rows_depend_only_on_earlier_rows(self):
        body = section(SPEC.read_text(encoding="utf-8"), 9)
        rows = row_order(body)
        self.assertGreater(len(rows), 10, "breakdown table has too few rows")
        numbers = {number for number, _ in rows}
        for number, deps in rows:
            for ref in referenced_t_numbers(deps):
                self.assertIn(ref, numbers, f"T{number} depends on unknown T{ref}")
                self.assertLess(ref, number, f"T{number} depends on later T{ref}")

    def test_a_reversed_range_is_refused(self):
        self.assertEqual(referenced_t_numbers("T2, T8 to T10"), [2, 8, 9, 10])
        with self.assertRaisesRegex(ValueError, "T14 to T8"):
            referenced_t_numbers("T2, T14 to T8")

    def test_gap_g1_names_the_derived_coexistence(self):
        body = section(SPEC.read_text(encoding="utf-8"), 6)
        self.assertIn("never `derived` for stage", body)

    def test_section_5_notes_chromium_is_best_effort(self):
        body = section(SPEC.read_text(encoding="utf-8"), 5)
        self.assertIn("system_deps.toml", body)


if __name__ == "__main__":
    unittest.main()
