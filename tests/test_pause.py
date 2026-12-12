"""The hard pause core: a pause that stops GitHub and agent activity. Fakes only.

The hard pause file lives beside the soft `drive.pause` file in temporary
directories, never the real state dir. The clock and every file read are
injected; no tracker, no units, no subprocess.
"""

import os
import tempfile
import unittest

from korapy import freeze, pause


def files(tmp):
    return {
        "pause_path": os.path.join(tmp, "drive.pause"),
        "hard_pause_path": os.path.join(tmp, "drive.pause.hard"),
        "freeze_path": os.path.join(tmp, "drive.freeze"),
    }


def write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class HardHoldsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-hard-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def test_missing_file_is_no_hold(self):
        self.assertIsNone(pause.hard_holds(self.paths["hard_pause_path"]))

    def test_present_file_holds_with_its_first_line(self):
        write(self.paths["hard_pause_path"], "protect the budget\nsecond line\n")
        self.assertEqual(pause.hard_holds(self.paths["hard_pause_path"]), "protect the budget")

    def test_empty_file_holds_with_the_operator_fallback(self):
        write(self.paths["hard_pause_path"], "\n")
        self.assertEqual(pause.hard_holds(self.paths["hard_pause_path"]), "paused by operator")

    def test_unreadable_path_raises(self):
        with self.assertRaises(OSError):
            pause.hard_holds(self.tmp.name)


class PauseViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-view-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def view(self, **over):
        params = dict(self.paths)
        params.update(over)
        return pause.pause_view(
            params["pause_path"],
            params["hard_pause_path"],
            params["freeze_path"],
            now=4600.0,
        )

    def test_nothing_standing_is_no_view(self):
        self.assertIsNone(self.view())

    def test_soft_pause_names_its_reason_and_time(self):
        write(self.paths["pause_path"], "operator break\n")
        moment = os.path.getmtime(self.paths["pause_path"])
        got = self.view()
        self.assertEqual(got["kind"], "soft")
        self.assertEqual(got["reason"], "operator break")
        self.assertEqual(got["since"], moment)

    def test_hard_pause_names_its_kind(self):
        write(self.paths["hard_pause_path"], "protect the budget\n")
        moment = os.path.getmtime(self.paths["hard_pause_path"])
        got = self.view()
        self.assertEqual(got["kind"], "hard")
        self.assertEqual(got["reason"], "protect the budget")
        self.assertEqual(got["since"], moment)

    def test_hard_wins_over_soft(self):
        write(self.paths["pause_path"], "operator break\n")
        write(self.paths["hard_pause_path"], "protect the budget\n")
        got = self.view()
        self.assertEqual(got["kind"], "hard")
        self.assertEqual(got["reason"], "protect the budget")

    def test_freeze_alone_reads_frozen_with_its_record_time(self):
        freeze.write_freeze(
            self.paths["freeze_path"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        got = self.view()
        self.assertEqual(got["kind"], "frozen")
        self.assertEqual(got["reason"], "frozen: sweep")
        self.assertEqual(got["since"], 1000.0)

    def test_soft_wins_over_a_standing_freeze(self):
        freeze.write_freeze(
            self.paths["freeze_path"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        write(self.paths["pause_path"], "operator break\n")
        got = self.view()
        self.assertEqual(got["kind"], "soft")
        self.assertEqual(got["reason"], "operator break")

    def test_corrupt_freeze_with_a_soft_pause_still_reads_soft(self):
        write(self.paths["freeze_path"], "{not json")
        write(self.paths["pause_path"], "operator break\n")
        got = self.view()
        self.assertEqual(got["kind"], "soft")

    def test_corrupt_freeze_alone_raises(self):
        write(self.paths["freeze_path"], "{not json")
        with self.assertRaises(freeze.FreezeError):
            self.view()


class PauseKindTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-kind-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def kind(self):
        return pause.pause_kind(self.paths["pause_path"], self.paths["hard_pause_path"])

    def test_nothing_standing_is_no_kind(self):
        self.assertIsNone(self.kind())

    def test_soft_file_reads_soft(self):
        write(self.paths["pause_path"], "operator break\n")
        self.assertEqual(self.kind(), "soft")

    def test_hard_file_reads_hard(self):
        write(self.paths["hard_pause_path"], "protect the budget\n")
        self.assertEqual(self.kind(), "hard")

    def test_hard_wins_over_soft(self):
        write(self.paths["pause_path"], "operator break\n")
        write(self.paths["hard_pause_path"], "protect the budget\n")
        self.assertEqual(self.kind(), "hard")

    def test_freeze_alone_is_no_kind(self):
        freeze.write_freeze(
            self.paths["freeze_path"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        self.assertIsNone(self.kind())

    def test_unreadable_hard_path_raises(self):
        os.makedirs(self.paths["hard_pause_path"])
        with self.assertRaises(OSError):
            self.kind()


class WritePauseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-write-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def test_soft_write_holds_the_soft_file(self):
        kind = pause.write_pause(
            self.paths["pause_path"], self.paths["hard_pause_path"], hard=False, reason="break"
        )
        self.assertEqual(kind, "soft")
        with open(self.paths["pause_path"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "break\n")
        self.assertFalse(os.path.exists(self.paths["hard_pause_path"]))

    def test_hard_write_holds_the_hard_file(self):
        kind = pause.write_pause(
            self.paths["pause_path"],
            self.paths["hard_pause_path"],
            hard=True,
            reason="budget",
        )
        self.assertEqual(kind, "hard")
        with open(self.paths["hard_pause_path"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "budget\n")
        self.assertFalse(os.path.exists(self.paths["pause_path"]))

    def test_switching_modes_replaces_the_other_file(self):
        pause.write_pause(
            self.paths["pause_path"], self.paths["hard_pause_path"], hard=False, reason="break"
        )
        pause.write_pause(
            self.paths["pause_path"], self.paths["hard_pause_path"], hard=True, reason="budget"
        )
        self.assertFalse(os.path.exists(self.paths["pause_path"]))
        self.assertTrue(os.path.exists(self.paths["hard_pause_path"]))
        pause.write_pause(
            self.paths["pause_path"], self.paths["hard_pause_path"], hard=False, reason="back"
        )
        self.assertTrue(os.path.exists(self.paths["pause_path"]))
        self.assertFalse(os.path.exists(self.paths["hard_pause_path"]))

    def test_empty_reason_writes_an_empty_file(self):
        pause.write_pause(
            self.paths["pause_path"], self.paths["hard_pause_path"], hard=False, reason=""
        )
        with open(self.paths["pause_path"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "")

    def test_write_pause_creates_missing_parents_owner_only_under_a_permissive_umask(self):
        nested = os.path.join(self.tmp.name, "nested", "state")
        pause_path = os.path.join(nested, "drive.pause")
        hard_path = os.path.join(nested, "drive.pause.hard")
        old = os.umask(0o022)
        try:
            pause.write_pause(pause_path, hard_path, hard=False, reason="break")
        finally:
            os.umask(old)
        for part in (os.path.join(self.tmp.name, "nested"), nested):
            with self.subTest(part=part):
                self.assertEqual(os.stat(part).st_mode & 0o777, 0o700)


class ClearPausesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-clear-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def test_nothing_standing_clears_nothing(self):
        got = pause.clear_pauses(
            self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
        )
        self.assertEqual(got, {"cleared": [], "freeze_holds": False})

    def test_both_kinds_clear(self):
        write(self.paths["pause_path"], "break\n")
        write(self.paths["hard_pause_path"], "budget\n")
        got = pause.clear_pauses(
            self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
        )
        self.assertEqual(got, {"cleared": ["soft", "hard"], "freeze_holds": False})
        self.assertFalse(os.path.exists(self.paths["pause_path"]))
        self.assertFalse(os.path.exists(self.paths["hard_pause_path"]))

    def test_freeze_owned_pause_is_kept(self):
        freeze.write_freeze(
            self.paths["freeze_path"],
            reason="sweep",
            until=[],
            now=1000.0,
            owned_pause=True,
        )
        write(self.paths["pause_path"], "frozen: sweep\n")
        got = pause.clear_pauses(
            self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
        )
        self.assertEqual(got, {"cleared": [], "freeze_holds": True})
        self.assertTrue(os.path.exists(self.paths["pause_path"]))

    def test_operator_pause_beside_a_freeze_clears(self):
        freeze.write_freeze(
            self.paths["freeze_path"],
            reason="sweep",
            until=[],
            now=1000.0,
            owned_pause=False,
        )
        write(self.paths["pause_path"], "operator break\n")
        got = pause.clear_pauses(
            self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
        )
        self.assertEqual(got, {"cleared": ["soft"], "freeze_holds": True})
        self.assertFalse(os.path.exists(self.paths["pause_path"]))

    def test_diverged_freeze_pause_text_clears(self):
        freeze.write_freeze(
            self.paths["freeze_path"],
            reason="sweep",
            until=[],
            now=1000.0,
            owned_pause=True,
        )
        write(self.paths["pause_path"], "operator edit\n")
        got = pause.clear_pauses(
            self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
        )
        self.assertEqual(got, {"cleared": ["soft"], "freeze_holds": True})

    def test_corrupt_freeze_fails_closed(self):
        write(self.paths["freeze_path"], "{not json")
        write(self.paths["pause_path"], "break\n")
        with self.assertRaises(freeze.FreezeError):
            pause.clear_pauses(
                self.paths["pause_path"], self.paths["hard_pause_path"], self.paths["freeze_path"]
            )
        self.assertTrue(os.path.exists(self.paths["pause_path"]))


class PauseReasonHardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-reason-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def test_hard_file_wins_over_soft_and_matches_hard_holds(self):
        from korapy import drivestate

        write(self.paths["pause_path"], "operator break\n")
        write(self.paths["hard_pause_path"], "protect the budget\nsecond line\n")
        self.assertEqual(
            drivestate.pause_reason(
                self.paths["pause_path"], hard_path=self.paths["hard_pause_path"]
            ),
            pause.hard_holds(self.paths["hard_pause_path"]),
        )
        self.assertEqual(
            drivestate.pause_reason(
                self.paths["pause_path"], hard_path=self.paths["hard_pause_path"]
            ),
            "protect the budget",
        )

    def test_missing_hard_file_falls_back_to_soft(self):
        from korapy import drivestate

        write(self.paths["pause_path"], "operator break\n")
        self.assertEqual(
            drivestate.pause_reason(
                self.paths["pause_path"], hard_path=self.paths["hard_pause_path"]
            ),
            "operator break",
        )

    def test_empty_hard_file_reads_the_operator_fallback(self):
        from korapy import drivestate

        write(self.paths["hard_pause_path"], "\n")
        self.assertEqual(
            drivestate.pause_reason(
                self.paths["pause_path"], hard_path=self.paths["hard_pause_path"]
            ),
            "paused by operator",
        )


class DoctorPauseRowTest(unittest.TestCase):
    def test_no_reading_is_no_row(self):
        from korapy import doctor

        self.assertEqual(doctor.check_pause(None, 86400), [])

    def test_fresh_pause_is_ok(self):
        from korapy import doctor

        rows = doctor.check_pause(
            {"kind": "soft", "reason": "operator break", "since": 4540.0, "age_s": 60}, 86400
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "drive-pause")
        self.assertEqual(rows[0].status, "ok")
        self.assertIn("operator break", rows[0].detail)

    def test_hard_pause_names_its_kind(self):
        from korapy import doctor

        rows = doctor.check_pause(
            {"kind": "hard", "reason": "protect the budget", "since": 4540.0, "age_s": 60},
            86400,
        )
        self.assertEqual(rows[0].status, "ok")
        self.assertIn("hard", rows[0].detail)

    def test_stale_pause_warns_with_the_resume_fix(self):
        from korapy import doctor

        rows = doctor.check_pause(
            {"kind": "soft", "reason": "operator break", "since": 0.0, "age_s": 90000}, 86400
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("resume", rows[0].fix)

    def test_unreadable_pause_fails(self):
        from korapy import doctor

        rows = doctor.check_pause(RuntimeError("no permission"), 86400)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "fail")

    def test_frozen_stand_is_no_pause_row(self):
        from korapy import doctor

        rows = doctor.check_pause(
            {"kind": "frozen", "reason": "frozen: sweep", "since": 1000.0, "age_s": 60},
            86400,
        )
        self.assertEqual(rows, [])


class StatusKindTest(unittest.TestCase):
    """`drive_status` carries which pause file stands, for the dashboard loop row."""

    def setUp(self):
        import json as _json

        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-status-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)
        journal = os.path.join(self.tmp.name, "journal.jsonl")
        with open(journal, "w", encoding="utf-8") as handle:
            handle.write(_json.dumps({"event": "pass_start", "at": 1000.0}) + "\n")
            handle.write(_json.dumps({"event": "pass_end", "at": 1001.0, "exit": 0}) + "\n")
        self.paths["journal_path"] = journal
        self.paths["day_path"] = os.path.join(self.tmp.name, "starts.json")
        self.paths["lock_path"] = os.path.join(self.tmp.name, "drive.lock")

    def status(self):
        from korapy import drivestate

        return drivestate.drive_status(
            now=4600.0,
            max_starts=50,
            journal_path=self.paths["journal_path"],
            pause_path=self.paths["pause_path"],
            hard_pause_path=self.paths["hard_pause_path"],
            freeze_path=self.paths["freeze_path"],
            day_path=self.paths["day_path"],
            lock_path=self.paths["lock_path"],
        )

    def test_nothing_standing_is_no_kind(self):
        got = self.status()
        self.assertFalse(got["paused"])
        self.assertIsNone(got["pause_kind"])

    def test_soft_pause_reads_soft(self):
        write(self.paths["pause_path"], "operator break\n")
        got = self.status()
        self.assertTrue(got["paused"])
        self.assertEqual(got["pause_kind"], "soft")
        self.assertEqual(got["pause_reason"], "operator break")

    def test_hard_pause_reads_hard(self):
        write(self.paths["hard_pause_path"], "protect the budget\n")
        got = self.status()
        self.assertTrue(got["paused"])
        self.assertEqual(got["pause_kind"], "hard")
        self.assertEqual(got["pause_reason"], "protect the budget")

    def test_hard_wins_over_soft(self):
        write(self.paths["pause_path"], "operator break\n")
        write(self.paths["hard_pause_path"], "protect the budget\n")
        got = self.status()
        self.assertEqual(got["pause_kind"], "hard")

    def test_freeze_alone_is_no_kind(self):
        freeze.write_freeze(
            self.paths["freeze_path"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        got = self.status()
        self.assertTrue(got["frozen"])
        self.assertIsNone(got["pause_kind"])

    def test_corrupt_freeze_beside_a_soft_pause_reads_soft_and_frozen(self):
        write(self.paths["freeze_path"], "{not json")
        write(self.paths["pause_path"], "operator break\n")
        got = self.status()
        self.assertTrue(got["frozen"])
        self.assertIsNotNone(got["freeze_error"])
        self.assertEqual(got["pause_kind"], "soft")
        self.assertEqual(got["pause_reason"], "operator break")


class PauseMaxAgeTest(unittest.TestCase):
    def test_default_matches_the_freeze_window(self):
        self.assertEqual(pause.DEFAULT_MAX_AGE_S, freeze.DEFAULT_MAX_AGE_S)

    def test_non_positive_max_ages_raise_like_the_freeze_check(self):
        for bad in (0, -1, True, "60"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    pause.check_max_age(bad)
                with self.assertRaises(ValueError):
                    freeze._positive_seconds(bad)


if __name__ == "__main__":
    unittest.main()
