"""The ship gate: rerun-once, give-up records, and the retry rule.

The loop's ship step runs the full local suite as its takeoff gate on
a host that runs agents at the same time. Under load the suite fails
on timing, so the gate reruns only the failed tests once before it
counts the failure, records which tests failed, and a gave-up ship
shows in snapshot attention until the loop retries it past the
cool-down once load sits below the admission setting. Pure core over
plain data; the file reads and the clock stay at the edges, so tests
pin everything here. No subprocess, no network, no state dir.
"""

import os
import tempfile
import time
import unittest

from korapy import admission, shipgate


class ParseFailedIds(unittest.TestCase):
    def test_fail_and_error_lines_become_dotted_ids(self):
        text = (
            "FAIL: test_y_inside_tmux_with_clipboard_off_says_unverified "
            "(tests.test_tui_smoke.TuiSmoke)\n"
            "ERROR: test_plain_log (tests.test_tui_smoke.PlainLog)\n"
            "ok\n"
        )
        self.assertEqual(
            shipgate.parse_failed_ids(text),
            [
                "tests.test_tui_smoke.TuiSmoke."
                "test_y_inside_tmux_with_clipboard_off_says_unverified",
                "tests.test_tui_smoke.PlainLog.test_plain_log",
            ],
        )

    def test_repeats_list_once_in_first_seen_order(self):
        text = (
            "FAIL: test_b (tests.test_m.C)\n"
            "FAIL: test_a (tests.test_m.C)\n"
            "FAIL: test_b (tests.test_m.C)\n"
        )
        self.assertEqual(
            shipgate.parse_failed_ids(text),
            ["tests.test_m.C.test_b", "tests.test_m.C.test_a"],
        )

    def test_a_subtest_failure_lists_its_parent_test(self):
        text = "FAIL: test_y (tests.test_m.C) (load=5.5)\n"
        self.assertEqual(shipgate.parse_failed_ids(text), ["tests.test_m.C.test_y"])

    def test_a_subtest_failure_lists_its_parent_test(self):
        text = "FAIL: test_y (tests.test_m.C) (load=5.5)\n"
        self.assertEqual(shipgate.parse_failed_ids(text), ["tests.test_m.C.test_y"])

    def test_noise_and_traceback_lines_never_list(self):
        text = (
            "Ran 12410 tests in 530.123s\n"
            "FAILED (failures=17)\n"
            '  File "tests/test_tui_smoke.py", line 1351, in test_y\n'
            "AssertionError: timed out\n"
        )
        self.assertEqual(shipgate.parse_failed_ids(text), [])

    def test_wrong_shapes_never_list(self):
        self.assertEqual(shipgate.parse_failed_ids(""), [])
        self.assertEqual(shipgate.parse_failed_ids(None), [])
        self.assertEqual(shipgate.parse_failed_ids("FAIL: \n"), [])


class RerunArgv(unittest.TestCase):
    def test_ids_ride_the_plain_runner(self):
        self.assertEqual(
            shipgate.rerun_argv(["tests.test_m.C.test_b"]),
            ("python", "-m", "unittest", "tests.test_m.C.test_b"),
        )

    def test_empty_ids_run_the_runner_alone(self):
        self.assertEqual(shipgate.rerun_argv([]), ("python", "-m", "unittest"))


class ScaleTimeout(unittest.TestCase):
    def test_idle_host_keeps_the_base(self):
        self.assertEqual(shipgate.scale_timeout(30.0, 0.2, 8), 30.0)

    def test_loaded_host_scales_by_load_per_cpu(self):
        self.assertEqual(shipgate.scale_timeout(30.0, 5.0, 4), 37.5)

    def test_the_bound_caps_at_four_times(self):
        self.assertEqual(shipgate.scale_timeout(15.0, 40.0, 4), 60.0)

    def test_unknown_load_keeps_the_base(self):
        self.assertEqual(shipgate.scale_timeout(15.0, None, 4), 15.0)
        self.assertEqual(shipgate.scale_timeout(15.0, 2.0, 0), 15.0)
        self.assertEqual(shipgate.scale_timeout(15.0, 2.0, None), 15.0)

    def test_unusable_bases_pass_through(self):
        self.assertEqual(shipgate.scale_timeout(0, 5.0, 4), 0)
        self.assertEqual(shipgate.scale_timeout(-3.0, 5.0, 4), -3.0)


class SmokeTimeout(unittest.TestCase):
    def test_live_reading_scales_the_base(self):
        seen = shipgate.smoke_timeout(30.0, load1_fn=lambda: 10.0, cpus_fn=lambda: 4)
        self.assertEqual(seen, 75.0)

    def test_unreadable_load_keeps_the_base(self):
        seen = shipgate.smoke_timeout(
            30.0,
            load1_fn=lambda: (_ for _ in ()).throw(OSError("no load")),
            cpus_fn=lambda: 4,
        )
        self.assertEqual(seen, 30.0)


class RetryDue(unittest.TestCase):
    def record(self, first_seen):
        return {
            "branch": "fix/2330-the-ship-gate",
            "ticket": 2330,
            "failed_tests": ["tests.test_m.C.test_b"],
            "log": "/tmp/ship.log",
            "first_seen": first_seen,
            "last_seen": first_seen,
            "count": 1,
        }

    def test_due_past_the_cooldown_under_load(self):
        now = time.time()
        self.assertTrue(shipgate.retry_due(self.record(now - 2000), now, 1800, 0.4, 1.2))

    def test_waiting_inside_the_cooldown(self):
        now = time.time()
        self.assertFalse(shipgate.retry_due(self.record(now - 100), now, 1800, 0.4, 1.2))

    def test_hot_host_never_reads_due(self):
        now = time.time()
        self.assertFalse(shipgate.retry_due(self.record(now - 7200), now, 1800, 5.5, 1.2))

    def test_unknown_load_never_reads_due(self):
        now = time.time()
        self.assertFalse(shipgate.retry_due(self.record(now - 7200), now, 1800, None, 1.2))

    def test_unusable_records_never_read_due(self):
        now = time.time()
        self.assertFalse(shipgate.retry_due({}, now, 1800, 0.4, 1.2))
        self.assertFalse(shipgate.retry_due(self.record("soon"), now, 1800, 0.4, 1.2))
        self.assertFalse(shipgate.retry_due(self.record(now - 7200), "now", 1800, 0.4, 1.2))

    def test_load_threshold_matches_admission(self):
        self.assertEqual(shipgate.DEFAULT_MAX_LOAD_FACTOR, admission.DEFAULT_MAX_LOAD_FACTOR)


class StaleRows(unittest.TestCase):
    def test_a_gave_up_ship_lists_with_tests_and_log(self):
        now = time.time()
        records = {
            "fix/2330-the-ship-gate": {
                "branch": "fix/2330-the-ship-gate",
                "ticket": 2330,
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "first_seen": now - 400,
                "last_seen": now - 400,
                "count": 2,
            }
        }
        rows = shipgate.stale(records, now, 1800, 0.4, 1.2)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["ticket"], 2330)
        self.assertEqual(row["branch"], "fix/2330-the-ship-gate")
        self.assertEqual(row["failed_tests"], ["tests.test_m.C.test_b"])
        self.assertEqual(row["log"], "/tmp/ship.log")
        self.assertEqual(row["count"], 2)
        self.assertFalse(row["retry_due"])

    def test_retry_due_flags_once_cool_and_calm(self):
        now = time.time()
        records = {
            "fix/2330-the-ship-gate": {
                "branch": "fix/2330-the-ship-gate",
                "ticket": 2330,
                "failed_tests": [],
                "log": "/tmp/ship.log",
                "first_seen": now - 7200,
                "last_seen": now - 7200,
                "count": 1,
            }
        }
        (row,) = shipgate.stale(records, now, 1800, 0.4, 1.2)
        self.assertTrue(row["retry_due"])

    def test_an_unticketed_branch_still_lists(self):
        now = time.time()
        records = {
            "unknown": {
                "branch": "unknown",
                "ticket": None,
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "first_seen": now - 7200,
                "last_seen": now - 7200,
                "count": 1,
            }
        }
        (row,) = shipgate.stale(records, now, 1800, 0.4, 1.2)
        self.assertIsNone(row["ticket"])
        self.assertEqual(row["branch"], "unknown")

    def test_two_branches_list_sorted_by_ref(self):
        now = time.time()

        def record(branch, ticket):
            return {
                "branch": branch,
                "ticket": ticket,
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "first_seen": now - 7200,
                "last_seen": now - 7200,
                "count": 1,
            }

        records = {
            "fix/9-second": record("fix/9-second", 9),
            "fix/2-first": record("fix/2-first", 2),
        }
        rows = shipgate.stale(records, now, 1800, 0.4, 1.2)
        self.assertEqual([row["ref"] for row in rows], ["fix/2-first", "fix/9-second"])

    def test_an_unticketed_branch_still_lists(self):
        now = time.time()
        records = {
            "unknown": {
                "branch": "unknown",
                "ticket": None,
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "first_seen": now - 7200,
                "last_seen": now - 7200,
                "count": 1,
            }
        }
        (row,) = shipgate.stale(records, now, 1800, 0.4, 1.2)
        self.assertIsNone(row["ticket"])
        self.assertEqual(row["branch"], "unknown")

    def test_malformed_rows_never_list(self):
        now = time.time()
        records = {
            "fix/1-a": {"branch": "fix/1-a"},
            "fix/2-b": "not-a-dict",
            "fix/3-c": {
                "branch": "fix/3-c",
                "ticket": 3,
                "failed_tests": "not-a-list",
                "log": "/tmp/ship.log",
                "first_seen": now - 10,
                "last_seen": now - 10,
                "count": 1,
            },
        }
        self.assertEqual(shipgate.stale(records, now, 1800, 0.4, 1.2), [])
        self.assertEqual(shipgate.stale(None, now, 1800, 0.4, 1.2), [])

    def test_an_unreadable_now_lists_nothing(self):
        self.assertEqual(
            shipgate.stale({}, "now", 1800, 0.4, 1.2),
            [],
        )


class UpdateAndPrune(unittest.TestCase):
    def test_a_repeat_bumps_the_count(self):
        now = 1700000000.0
        first = shipgate.update({}, "fix/1-a", 1, ["t1"], "/tmp/ship.log", now)
        second = shipgate.update(first, "fix/1-a", 1, ["t1"], "/tmp/ship.log", now + 5)
        self.assertEqual(second["fix/1-a"]["count"], 2)
        self.assertEqual(second["fix/1-a"]["first_seen"], now)

    def test_changed_failures_start_over(self):
        now = 1700000000.0
        first = shipgate.update({}, "fix/1-a", 1, ["t1"], "/tmp/ship.log", now)
        second = shipgate.update(first, "fix/1-a", 1, ["t2"], "/tmp/ship.log", now + 5)
        self.assertEqual(second["fix/1-a"]["count"], 1)
        self.assertEqual(second["fix/1-a"]["failed_tests"], ["t2"])

    def test_inputs_never_mutate(self):
        records = {}
        shipgate.update(records, "fix/1-a", 1, ["t1"], "/tmp/ship.log", 1700000000.0)
        self.assertEqual(records, {})


class RecordFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = os.path.join(tmp.name, "state")
        os.makedirs(self.state)

    def test_save_and_load_round_trip(self):
        path = os.path.join(self.state, "ship-giveups.json")
        records = shipgate.update({}, "fix/1-a", 1, ["t1"], "/tmp/ship.log", 1700000000.0)
        shipgate.save(records, path)
        self.assertEqual(shipgate.load(path), records)

    def test_missing_file_reads_empty(self):
        self.assertEqual(shipgate.load(os.path.join(self.state, "absent.json")), {})

    def test_clear_forgets_one_branch(self):
        path = os.path.join(self.state, "ship-giveups.json")
        records = shipgate.update({}, "fix/1-a", 1, ["t1"], "/tmp/ship.log", 1700000000.0)
        shipgate.save(records, path)
        self.assertTrue(shipgate.clear("fix/1-a", path))
        self.assertEqual(shipgate.load(path), {})
        self.assertFalse(shipgate.clear("fix/1-a", path))


if __name__ == "__main__":
    unittest.main()
