"""The milestone-table renderer: sorting, scopes and marker handling.

Only the pure core is tested here. Fetching milestones shells out to
`gh`, which touches the network, so no test calls it: the seam stays
untested and the doc stays offline.
"""

import importlib.util
import unittest
from pathlib import Path


def load_script():
    """The generator by file location: `scripts/` is not a package."""
    path = Path(__file__).resolve().parent.parent / "scripts" / "gen_releases_table.py"
    spec = importlib.util.spec_from_file_location("gen_releases_table", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_script = load_script()
DATE_LINE = _script.DATE_LINE
TABLE_END = _script.TABLE_END
TABLE_START = _script.TABLE_START
render = _script.render
scope_of = _script.scope_of
table_in = _script.table_in


def entry(title, due=None, opened=0, closed=0):
    return {"title": title, "due_on": due, "open_issues": opened, "closed_issues": closed}


class Render(unittest.TestCase):
    def test_earliest_due_first_undated_last(self):
        rows = render(
            [
                entry("Housekeeping"),
                entry("v0.3.0 Visible", "2026-12-14T00:00:00Z"),
                entry("v0.2.0 Safe and cheap", "2026-12-07T00:00:00Z"),
            ]
        ).splitlines()
        titles = [line.split("|")[1].strip() for line in rows if line.startswith("| `")]
        self.assertEqual(titles, ["`v0.2.0 Safe and cheap`", "`v0.3.0 Visible`", "`Housekeeping`"])

    def test_due_dates_render_as_days_and_missing_as_none(self):
        rows = render(
            [entry("v0.2.0 Safe and cheap", "2026-12-07T00:00:00Z"), entry("Housekeeping")]
        )
        self.assertIn("| 2026-12-07 |", rows)
        self.assertIn("| none |", rows)

    def test_counts_ride_each_row_and_the_date_line_leads(self):
        rows = render([entry("v0.2.0 Safe and cheap", "2026-12-07T00:00:00Z", opened=29, closed=1)])
        self.assertTrue(rows.startswith(DATE_LINE))
        self.assertIn("| 29 | 1 |", rows)

    def test_unknown_title_gets_an_empty_scope(self):
        self.assertEqual(scope_of("v9.9.9 Far future"), "")

    def test_every_known_milestone_has_a_scope(self):
        for title in (
            "v0.2.0 Safe and cheap",
            "v0.3.0 Visible",
            "v0.4.0 Self-driving",
            "v0.5.0 Onboard and extend",
            "Housekeeping",
        ):
            self.assertTrue(scope_of(title), title)

    def test_marker_round_trip_is_stable(self):
        body = render([entry("Housekeeping")])
        text = f"before\n{TABLE_START}\n{body}{TABLE_END}\nafter\n"
        self.assertEqual(table_in(text), body)


if __name__ == "__main__":
    unittest.main()
