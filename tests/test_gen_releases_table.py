"""The milestone-table renderer: sorting, scopes and marker handling.

Only the pure core is tested here. Fetching milestones shells out to
`gh`, which touches the network, so no test calls it: the seam stays
untested and the doc stays offline.
"""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock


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
main = _script.main
render = _script.render
run = _script.run
scope_of = _script.scope_of
table_in = _script.table_in
unknown_titles = _script.unknown_titles
without_date = _script.without_date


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


class DateLine(unittest.TestCase):
    def test_same_rows_rendered_on_different_days_differ_only_by_date(self):
        rows = [entry("v0.2.0 Safe and cheap", "2026-12-07T00:00:00Z", opened=29)]
        old = render(rows, as_of="2026-01-02")
        new = render(rows, as_of="2026-12-01")
        self.assertNotEqual(old, new)
        self.assertEqual(without_date(old), without_date(new))

    def test_changed_rows_still_count_as_drift_without_the_date(self):
        old = render([entry("Housekeeping", opened=1)], as_of="2026-01-02")
        new = render([entry("Housekeeping", opened=2)], as_of="2026-01-02")
        self.assertNotEqual(without_date(old), without_date(new))


class CheckMode(unittest.TestCase):
    def _doc_with(self, body):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(f"before\n{TABLE_START}\n{body}{TABLE_END}\nafter\n")
        tmp.close()
        return tmp.name

    def test_check_passes_when_only_the_date_line_differs(self):
        rows = [entry("Housekeeping", opened=3)]
        stored = render(rows, as_of="2026-01-02")
        path = self._doc_with(stored)
        try:
            with mock.patch.object(_script, "DOC", Path(path)):
                with mock.patch.object(_script, "fetch_milestones", return_value=rows):
                    with mock.patch.object(_script, "render", wraps=render) as wrapped:
                        wrapped.side_effect = lambda milestones, as_of=None: render(
                            milestones, as_of="2026-12-01"
                        )
                        self.assertEqual(main(["--check"]), 0)
        finally:
            Path(path).unlink()

    def test_check_fails_when_a_row_drifts(self):
        stored = render([entry("Housekeeping", opened=3)], as_of="2026-01-02")
        path = self._doc_with(stored)
        try:
            with mock.patch.object(_script, "DOC", Path(path)):
                with mock.patch.object(
                    _script,
                    "fetch_milestones",
                    return_value=[entry("Housekeeping", opened=4)],
                ):
                    with self.assertRaises(SystemExit):
                        main(["--check"])
        finally:
            Path(path).unlink()


class WriteMode(unittest.TestCase):
    def _doc_with(self, body):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(f"before\n{TABLE_START}\n{body}{TABLE_END}\nafter\n")
        tmp.close()
        return tmp.name

    def test_write_rewrites_table_between_markers(self):
        rows = [entry("v0.2.0 Safe and cheap", "2026-12-07T00:00:00Z", opened=29, closed=1)]
        stored = render(rows, as_of="2026-01-02")
        path = self._doc_with(stored)
        try:
            with mock.patch.object(_script, "DOC", Path(path)):
                with mock.patch.object(_script, "fetch_milestones", return_value=rows):
                    self.assertEqual(main([]), 0)
            back = Path(path).read_text(encoding="utf-8")
            self.assertTrue(back.startswith("before\n"))
            self.assertTrue(back.endswith("after\n"))
            self.assertEqual(without_date(table_in(back)), without_date(render(rows)))
            self.assertIn(DATE_LINE, table_in(back))
        finally:
            Path(path).unlink()


class MissingMarkers(unittest.TestCase):
    def _doc_without_markers(self):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write("before\nno markers here\nafter\n")
        tmp.close()
        return tmp.name

    def _run_main(self, argv, path):
        err = io.StringIO()
        fetch = mock.Mock(return_value=[entry("Housekeeping")])
        with mock.patch.object(_script, "DOC", Path(path)):
            with mock.patch.object(_script, "fetch_milestones", fetch):
                with contextlib.redirect_stderr(err):
                    with self.assertRaises(SystemExit) as caught:
                        main(argv)
        return caught.exception.code, err.getvalue(), fetch

    def test_write_without_markers_exits_4_before_fetch(self):
        path = self._doc_without_markers()
        try:
            code, message, fetch = self._run_main([], path)
        finally:
            Path(path).unlink()
        self.assertEqual(code, 4)
        fetch.assert_not_called()
        self.assertEqual(len(message.strip().splitlines()), 1)

    def test_start_without_end_exits_4_before_fetch(self):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(f"before\n{TABLE_START}\nno end marker here\nafter\n")
        tmp.close()
        try:
            code, message, fetch = self._run_main([], tmp.name)
        finally:
            Path(tmp.name).unlink()
        self.assertEqual(code, 4)
        fetch.assert_not_called()
        self.assertEqual(len(message.strip().splitlines()), 1)

    def test_reversed_markers_exits_4_before_fetch(self):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(f"before\n{TABLE_END}\n{TABLE_START}\nafter\n")
        tmp.close()
        try:
            code, message, fetch = self._run_main([], tmp.name)
        finally:
            Path(tmp.name).unlink()
        self.assertEqual(code, 4)
        fetch.assert_not_called()
        self.assertEqual(len(message.strip().splitlines()), 1)

    def test_duplicated_markers_exit_4_before_fetch(self):
        start, end = TABLE_START, TABLE_END
        shapes = {
            "start twice": [start, start, end],
            "end twice": [start, end, end],
            "valid pair after a stray end": [end, start, end],
            "two pairs": [start, end, start, end],
        }
        for name, markers in shapes.items():
            for argv in ([], ["--check"]):
                with self.subTest(shape=name, argv=argv):
                    text = "before\n" + "\nrow\n".join(markers) + "\nafter\n"
                    with tempfile.TemporaryDirectory() as tmp:
                        path = Path(tmp) / "doc.md"
                        path.write_text(text, encoding="utf-8")
                        code, message, fetch = self._run_main(argv, path)
                        self.assertEqual(path.read_text(encoding="utf-8"), text)
                    self.assertEqual(code, 4)
                    fetch.assert_not_called()
                    self.assertEqual(len(message.strip().splitlines()), 1)

    def test_check_without_markers_exits_4_before_fetch(self):
        path = self._doc_without_markers()
        try:
            code, message, fetch = self._run_main(["--check"], path)
        finally:
            Path(path).unlink()
        self.assertEqual(code, 4)
        fetch.assert_not_called()
        self.assertEqual(len(message.strip().splitlines()), 1)


class UnknownScope(unittest.TestCase):
    def _doc_with(self, body):
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(f"before\n{TABLE_START}\n{body}{TABLE_END}\nafter\n")
        tmp.close()
        return tmp.name

    def _run_main(self, argv, rows):
        stored = render(rows, as_of="2026-01-02")
        path = self._doc_with(stored)
        err = io.StringIO()
        try:
            with mock.patch.object(_script, "DOC", Path(path)):
                with mock.patch.object(_script, "fetch_milestones", return_value=rows):
                    with contextlib.redirect_stderr(err):
                        code = main(argv)
        finally:
            Path(path).unlink()
        return code, err.getvalue()

    def test_known_titles_report_nothing_unknown(self):
        self.assertEqual(
            unknown_titles([entry("v0.2.0 Safe and cheap"), entry("Housekeeping")]),
            [],
        )

    def test_retitled_milestone_is_reported_once_by_name(self):
        rows = [entry("v0.3.0 Showcase"), entry("v0.3.0 Showcase"), entry("Housekeeping")]
        self.assertEqual(unknown_titles(rows), ["v0.3.0 Showcase"])

    def test_blank_titles_are_not_reported(self):
        self.assertEqual(unknown_titles([entry(""), {"title": ""}, {"title": None}]), [])

    def test_whitespace_only_titles_are_not_reported(self):
        rows = [entry(" "), entry("\t \n"), entry("v0.3.0 Showcase")]
        self.assertEqual(unknown_titles(rows), ["v0.3.0 Showcase"])

    def test_write_warns_naming_the_unknown_title(self):
        rows = [entry("v0.3.0 Showcase", "2026-12-14T00:00:00Z", opened=1)]
        code, message = self._run_main([], rows)
        self.assertEqual(code, 0)
        self.assertIn("v0.3.0 Showcase", message)

    def test_check_fails_naming_the_unknown_title(self):
        rows = [entry("v0.3.0 Showcase", "2026-12-14T00:00:00Z", opened=1)]
        stored = render(rows, as_of="2026-01-02")
        path = self._doc_with(stored)
        err = io.StringIO()
        try:
            with mock.patch.object(_script, "DOC", Path(path)):
                with mock.patch.object(_script, "fetch_milestones", return_value=rows):
                    with mock.patch.object(_script, "render", wraps=render) as wrapped:
                        wrapped.side_effect = lambda milestones, as_of=None: render(
                            milestones, as_of="2026-12-01"
                        )
                        with contextlib.redirect_stderr(err):
                            with self.assertRaises(SystemExit) as caught:
                                main(["--check"])
        finally:
            Path(path).unlink()
        self.assertIn("v0.3.0 Showcase", err.getvalue())
        self.assertIn("v0.3.0 Showcase", str(caught.exception.code))

    def test_write_stays_quiet_for_known_titles(self):
        rows = [entry("Housekeeping", opened=3)]
        code, message = self._run_main([], rows)
        self.assertEqual(code, 0)
        self.assertEqual(message, "")

    def test_write_warns_once_for_a_repeated_unknown_title(self):
        rows = [
            entry("v0.3.0 Showcase", "2026-12-14T00:00:00Z", opened=1),
            entry("v0.3.0 Showcase", "2026-12-14T00:00:00Z", opened=1),
        ]
        code, message = self._run_main([], rows)
        self.assertEqual(code, 0)
        self.assertEqual(len(message.strip().splitlines()), 1)
        self.assertIn("v0.3.0 Showcase", message)

    def test_write_stays_quiet_for_blank_titles(self):
        rows = [entry("", opened=1)]
        code, message = self._run_main([], rows)
        self.assertEqual(code, 0)
        self.assertEqual(message, "")


class RunExitCode(unittest.TestCase):
    def test_gh_failure_exits_3_for_an_unreachable_tracker(self):
        proc = mock.Mock(returncode=1, stdout="", stderr="rate limited")
        with mock.patch.object(_script.subprocess, "run", return_value=proc):
            with self.assertRaises(SystemExit) as caught:
                run(["gh", "nope"])
        self.assertEqual(caught.exception.code, 3)


if __name__ == "__main__":
    unittest.main()
