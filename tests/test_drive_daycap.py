"""The daily start cap counts only fresh starts and never fails silently.

Fakes only: the store is a temporary board store; every host read
(projects, live state, limits, quotas, ledger, labels) is injected
plain data; the journal and day counter live in temporary
directories, never the real state dir. No tracker, no network, no
subprocess. Ticket 1043: the cap used to spend its allowance on
restarts, resumes and review rounds, and blocked the fleet without
telling anyone.
"""

import io
import json
import os
import tempfile
import unittest

from korapy import doctor, drive, drivestate, registry
from tests.test_drive import stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_drive_stuck import AGENT, NOW, claimed, stuck_pass, wants
from tests.test_tracker import FakeTracker, reading

WORKER = AGENT
FINISHED = registry.FINISHED
LIVE = registry.LIVE


def capped_day(tmp, used):
    """A day-counter path with `used` starts already on today's date."""
    path = os.path.join(tmp, "starts.json")
    drive.write_day_count(path, drivestate._day_string(NOW), used)
    return path


class ResolveCapTest(unittest.TestCase):
    def test_zero_disables_the_cap(self):
        self.assertIsNone(drivestate.resolve_max_starts(0))

    def test_a_positive_cap_passes_through(self):
        self.assertEqual(drivestate.resolve_max_starts(50), 50)
        self.assertEqual(drivestate.resolve_max_starts(1), 1)

    def test_a_negative_cap_is_a_usage_error(self):
        with self.assertRaises(ValueError):
            drivestate.resolve_max_starts(-1)

    def test_a_non_integer_cap_is_a_usage_error(self):
        for bad in (True, "50", 1.5, None):
            with self.subTest(raw=bad):
                with self.assertRaises(ValueError):
                    drivestate.resolve_max_starts(bad)


class OnlyFreshStartsCountTest(unittest.TestCase):
    """Each gated kind, one verdict at the cap: starts hold, the rest run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-kinds-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_at_cap(self, store, **fields):
        day = capped_day(self.tmp.name, 1)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            day_path=day,
            max_starts=1,
            now=NOW,
            **fields,
        )
        return code, out.getvalue(), err.getvalue(), launcher, day

    def day_starts(self, day):
        with open(day, encoding="utf-8") as handle:
            return json.load(handle)["starts"]

    def test_a_fresh_start_is_held_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, err, launcher, day = self.run_at_cap(
            store, found=[("blue", [("app", 7, "start")])]
        )
        self.assertEqual(code, 1)
        self.assertEqual(launcher.calls, [])
        self.assertIn("day cap", out)
        self.assertEqual(self.day_starts(day), 1)

    def test_a_research_start_is_held_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, _, launcher, day = self.run_at_cap(
            store, found=[("blue", [("app", 7, "research")])]
        )
        self.assertEqual(code, 1)
        self.assertEqual(launcher.calls, [])
        self.assertIn("day cap", out)
        self.assertEqual(self.day_starts(day), 1)

    def test_a_reviewer_launch_is_exempt_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        code, _, _, launcher, day = self.run_at_cap(
            store,
            found=[("blue", [("app", 7, "review")])],
            fake_tracker=fake,
            agent_states={WORKER: (FINISHED, NOW - 10.0)},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")
        self.assertEqual(self.day_starts(day), 1)

    def test_a_send_back_fix_is_exempt_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        code, _, _, launcher, day = self.run_at_cap(
            store,
            found=[("blue", [("app", 7, "fix")])],
            fake_tracker=fake,
            agent_states={},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "fix")
        self.assertEqual(self.day_starts(day), 1)

    def test_a_resume_is_exempt_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        code, _, _, launcher, day = self.run_at_cap(
            store,
            found=[("blue", [("app", 7, "fix")])],
            fake_tracker=fake,
            agent_states={WORKER: (LIVE, NOW - 10.0)},
            live_units=frozenset({("app", 7)}),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "resume")
        self.assertEqual(self.day_starts(day), 1)

    def test_a_stuck_restart_is_exempt_at_the_cap(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        day = capped_day(self.tmp.name, 1)
        out, err = io.StringIO(), io.StringIO()
        code = stuck_pass(
            store,
            self.lock,
            out,
            err,
            **wants(self.policies, ("app", 7)),
            restarts_path=os.path.join(self.tmp.name, "restarts.json"),
            day_path=day,
            max_starts=1,
        )
        self.assertEqual(code, 0)
        self.assertIn("restarted", out.getvalue())
        self.assertNotIn("day cap", out.getvalue())
        self.assertEqual(self.day_starts(day), 1)


class CapSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-summary-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_capped_pass_prints_one_summary_line(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        day = capped_day(self.tmp.name, 1)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            day_path=day,
            max_starts=1,
            now=NOW,
        )
        self.assertEqual(code, 1)
        self.assertEqual(launcher.calls, [])
        lines = [line for line in err.getvalue().splitlines() if "start cap" in line]
        self.assertEqual(len(lines), 1)
        summary = lines[0]
        self.assertIn("2", summary)
        self.assertIn("1", summary)
        self.assertIn("drive.max_starts_per_day", summary)
        self.assertIn("midnight", summary)


class CapOffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-off-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.day = os.path.join(self.tmp.name, "starts.json")

    def test_zero_disables_the_cap(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            policy_dir=self.policies,
            launcher=launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            day_path=self.day,
            max_starts=0,
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 2)
        self.assertNotIn("day cap", out.getvalue())
        self.assertNotIn("day cap", err.getvalue())
        self.assertFalse(os.path.exists(self.day))


class DoctorCapRowTest(unittest.TestCase):
    def test_a_blocking_cap_fails_naming_the_setting_and_the_reset(self):
        rows = doctor.check_day_cap({"used": 50, "cap": 50, "held": 2}, now=NOW)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.name, "drive-cap")
        self.assertEqual(row.status, "fail")
        self.assertIn("drive.max_starts_per_day", row.detail)
        self.assertIn("50", row.detail)
        self.assertIn("midnight", row.detail)
        self.assertIn("drive.max_starts_per_day", row.fix)

    def test_no_row_without_a_reading_or_without_a_cap(self):
        self.assertEqual(doctor.check_day_cap(None, now=NOW), [])
        self.assertEqual(doctor.check_day_cap({"used": 0, "cap": None, "held": 0}, now=NOW), [])

    def test_no_row_while_starts_remain(self):
        self.assertEqual(doctor.check_day_cap({"used": 49, "cap": 50, "held": 0}, now=NOW), [])

    def test_no_row_at_the_cap_while_nothing_is_held(self):
        self.assertEqual(doctor.check_day_cap({"used": 50, "cap": 50, "held": 0}, now=NOW), [])
        self.assertIsNone(drivestate.day_cap_attention(used=50, cap=50, held=0))

    def test_a_blocking_cap_row_reaches_the_attention_seam(self):
        from korapy import dashboard, needsyou

        rows = doctor.check_day_cap({"used": 50, "cap": 50, "held": 3}, now=NOW)
        self.assertEqual(len(rows), 1)
        view = [
            {"name": row.name, "status": row.status, "detail": row.detail, "fix": row.fix}
            for row in rows
        ]
        failing = needsyou.doctor_failing(view)
        self.assertEqual([row["name"] for row in failing], ["drive-cap"])
        band = dashboard.attention([], view)
        self.assertEqual([row["name"] for row in band["doctor_failing"]], ["drive-cap"])

    def test_a_negative_cap_fails_naming_the_setting(self):
        rows = doctor.check_day_cap({"error": "negative"}, now=NOW)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "fail")
        self.assertIn("drive.max_starts_per_day", rows[0].detail)


class DriveStatusCapTest(unittest.TestCase):
    def status(self, tmp, now, max_starts, period_s=None):
        journal = os.path.join(tmp, "drive", "journal.jsonl")
        os.makedirs(os.path.dirname(journal), exist_ok=True)
        with open(journal, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"event": "pass_start", "at": now}) + "\n")
            handle.write(json.dumps({"event": "pass_end", "at": now, "exit": 0}) + "\n")
        return drivestate.drive_status(
            now=now,
            max_starts=max_starts,
            journal_path=journal,
            pause_path=os.path.join(tmp, "drive.pause"),
            day_path=os.path.join(tmp, "starts.json"),
            lock_path=os.path.join(tmp, "drive.lock"),
            period_s=period_s,
        )

    def test_disabled_cap_reports_no_cap(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-status-")
        self.addCleanup(tmp.cleanup)
        status = self.status(tmp.name, NOW, 0)
        self.assertIsNone(status["max_starts_per_day"])
        self.assertIsNone(status["starts_remaining"])
        self.assertEqual(status["starts_today"], 0)

    def test_enabled_cap_reports_counts(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-status-")
        self.addCleanup(tmp.cleanup)
        status = self.status(tmp.name, NOW, 50)
        self.assertEqual(status["max_starts_per_day"], 50)
        self.assertEqual(status["starts_remaining"], 50)

    def test_negative_cap_raises(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-status-")
        self.addCleanup(tmp.cleanup)
        with self.assertRaises(ValueError):
            self.status(tmp.name, NOW, -1)

    def test_status_defaults_to_no_pass_gap(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-status-")
        self.addCleanup(tmp.cleanup)
        status = self.status(tmp.name, NOW, 50)
        self.assertIsNone(status["pass_gap_s"])

    def test_status_carries_the_resolved_pass_gap(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-status-")
        self.addCleanup(tmp.cleanup)
        status = self.status(tmp.name, NOW, 50, period_s=1800)
        self.assertEqual(status["pass_gap_s"], 1800)


class DayRolloverTest(unittest.TestCase):
    def test_yesterdays_count_does_not_block_today(self):
        import datetime

        tmp = tempfile.TemporaryDirectory(prefix="korapy-daycap-rollover-")
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "board.sqlite")
        lock = os.path.join(tmp.name, "drive.lock")
        policies = os.path.join(tmp.name, "policies")
        os.makedirs(policies)
        day = os.path.join(tmp.name, "starts.json")
        yesterday = (
            (
                datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)
                - datetime.timedelta(days=1)
            )
            .date()
            .isoformat()
        )
        with open(day, "w", encoding="utf-8") as handle:
            json.dump({"date": yesterday, "starts": 50}, handle)
        store = stored(db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            lock,
            out,
            err,
            plan=False,
            policy_dir=policies,
            launcher=launcher,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            day_path=day,
            max_starts=2,
            now=NOW,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 2)
        with open(day, encoding="utf-8") as handle:
            counted = json.load(handle)
        self.assertEqual(counted["starts"], 2)


if __name__ == "__main__":
    unittest.main()
