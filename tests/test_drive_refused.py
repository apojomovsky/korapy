"""Refused-resume backoff and waiting-for-a-slot display (ticket 2237)."""

import io
import os
import unittest

from korapy import dashboard, drive
from tests import support


class RefusalKindTest(unittest.TestCase):
    def test_share_reason_reads_share(self):
        self.assertEqual(
            drive.refusal_kind("launch proj/worker refused: proj over its 100 cpu_m share"), "share"
        )

    def test_ceiling_reason_reads_cap(self):
        self.assertEqual(
            drive.refusal_kind("start proj app#7 refused: proj at 4 of 4 ceiling"), "cap"
        )

    def test_load_reason_reads_load(self):
        self.assertEqual(drive.refusal_kind("refused: host load 3.1 per cpu above max 1.2"), "load")

    def test_pause_reason_reads_pause(self):
        self.assertEqual(drive.refusal_kind("drive paused: waiting for the maintainer"), "pause")

    def test_unknown_reason_reads_slot(self):
        self.assertEqual(drive.refusal_kind("not started: boom"), "slot")


class RefusedBackoffTest(unittest.TestCase):
    def test_repeated_refusals_lengthen_the_wait(self):
        first = drive.refused_backoff_s(1, base_s=60, max_s=900)
        second = drive.refused_backoff_s(2, base_s=60, max_s=900)
        third = drive.refused_backoff_s(3, base_s=60, max_s=900)
        self.assertLess(first, second)
        self.assertLess(second, third)

    def test_the_wait_caps_at_the_bound(self):
        self.assertEqual(drive.refused_backoff_s(99, base_s=60, max_s=900), 900)

    def test_same_reason_keeps_counting(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        again = drive.record_refusal(
            saved, "app", 7, "share still full", now=1060.0, base_s=60, max_s=900
        )
        self.assertEqual(again[("app", 7)]["count"], 2)

    def test_a_new_reason_resets_the_count(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        saved = drive.record_refusal(
            saved, "app", 7, "share still full", now=1060.0, base_s=60, max_s=900
        )
        reset = drive.record_refusal(
            saved, "app", 7, "host load high", now=1120.0, base_s=60, max_s=900
        )
        self.assertEqual(reset[("app", 7)]["count"], 1)
        self.assertEqual(reset[("app", 7)]["kind"], "load")

    def test_a_waiting_ticket_stays_waiting_until_its_next_try(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        entry = saved[("app", 7)]
        self.assertEqual(drive.refused_plan(saved, "app", 7, now=1000.0)[0], "wait")
        self.assertEqual(
            drive.refused_plan(saved, "app", 7, now=float(entry["next_at"]) + 1)[0], "go"
        )

    def test_a_freed_slot_clears_the_projects_waiters(self):
        saved = drive.record_refusal({}, "app", 7, "share full", now=1000.0, base_s=60, max_s=900)
        saved = drive.record_refusal(
            saved, "other", 9, "share full", now=1000.0, base_s=60, max_s=900
        )
        cleared = drive.reset_refusals_on_free(
            saved,
            projects_for={("app", 7): "proj", ("other", 9): "other-proj"},
            freed_projects={"proj"},
        )
        self.assertNotIn(("app", 7), cleared)
        self.assertIn(("other", 9), cleared)

    def test_identical_reasons_do_not_log_again(self):
        empty, first_log = drive.record_refusal_with_logged({}, "app", 7, "share full", now=1000.0)
        self.assertTrue(first_log)
        # Same kind while waiting: the streak lengthens but stays quiet.
        saved2, again_log = drive.record_refusal_with_logged(
            empty, "app", 7, "share still full", now=1010.0
        )
        self.assertFalse(again_log)
        self.assertEqual(saved2[("app", 7)]["count"], 2)
        # A new kind logs again.
        _, new_log = drive.record_refusal_with_logged(
            saved2, "app", 7, "host load high", now=1020.0
        )
        self.assertTrue(new_log)


class ClaimBackoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-refused-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.state = os.path.join(self.tmp.name, "refused.json")

    def launch_pass(self, launcher, now, out=None, err=None):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, updated_at=1900.0)])
        out = out if out is not None else io.StringIO()
        err = err if err is not None else io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=launcher,
            now=now,
            refused_state_path=self.state,
        )
        return code, out, err

    def test_a_refused_launch_backs_off_then_retries_after_the_wait(self):
        from korapy import launch
        from tests.test_drive_claims import FakeLauncher

        failing = FakeLauncher()
        failing.errors[("app", 7)] = launch.CapFull(
            "launch blue/worker refused: blue at 1 of 1 ceiling"
        )
        code, out, err = self.launch_pass(failing, now=2000.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(failing.calls), 1)
        self.assertIn("waiting for a slot (cap)", out.getvalue())
        self.assertIn("waiting for a slot (cap)", err.getvalue())

        working = FakeLauncher()
        code, out2, err2 = self.launch_pass(working, now=2010.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 0)
        self.assertIn("waiting for a slot (cap)", out2.getvalue())
        self.assertNotIn("ceiling", err2.getvalue())

        code, out3, err3 = self.launch_pass(working, now=3000.0)
        self.assertEqual(code, 0)
        self.assertEqual(len(working.calls), 1)
        self.assertNotIn("waiting for a slot", out3.getvalue())


class WaitingDisplayTest(unittest.TestCase):
    def test_queued_wait_reads_as_waiting_for_a_slot(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (share)",
        }
        self.assertEqual(dashboard.describe_ticket(ticket), "waiting for a slot (share), round 0")

    def test_waiting_sentence_feeds_the_doing_line(self):
        ticket = {
            "stage": "queued",
            "round": 0,
            "pull": None,
            "wait": "app#7: waiting for a slot (share)",
        }
        entry = {"note": "", "last_seen": 2000.0, "ended_at": None, "outcome": None, "id": "x"}
        got = dashboard.agent_state(entry, "live", 2000.0, ticket=ticket)
        self.assertIn("waiting for a slot (share)", got["doing"])


if __name__ == "__main__":
    unittest.main()
