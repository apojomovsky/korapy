"""The shared test lane: one of N slots per lane, queued, with proof.

`korapy lane run --name tests -- CMD` takes one of the lane's slots
(lock files under the state dir, released on exit or a dead holder)
and runs the command, waiting in a queue otherwise. Exit codes pass
through; a wait past the deadline exits 75. Every run appends one
journal row the doctor's readiness row reads.
"""

import os
import unittest

from korapy import lane


class FakeFlock:
    """Non-blocking locks over a dict: None means free."""

    def __init__(self):
        self.held = {}
        self.releases = 0

    def flock(self, path):
        if self.held.get(path):
            return None
        handle = object()
        self.held[path] = handle
        return handle

    def release(self, handle):
        for path, other in list(self.held.items()):
            if other is handle:
                del self.held[path]
                self.releases += 1
                return
        raise AssertionError("releasing a lock the lane never held")


class Clock:
    def __init__(self):
        self.ticks = [1000.0]
        self.sleeps = []

    def monotonic(self):
        return self.ticks[-1]

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.ticks.append(self.ticks[-1] + seconds)

    def advance(self, seconds):
        self.ticks.append(self.ticks[-1] + seconds)


def paths(name, slots, env):
    return [lane.slot_path(name, i, env) for i in range(slots)]


def runner(exit_code=0, seen=None):
    seen = [] if seen is None else seen

    def run(argv, cwd):
        seen.append((tuple(argv), cwd))
        return exit_code

    return run


class SlotPaths(unittest.TestCase):
    def test_slots_live_under_the_state_dir(self):
        env = {"KORAPY_STATE": "/tmp/state-x"}
        self.assertEqual(lane.slot_path("tests", 0, env), "/tmp/state-x/lanes/tests-0.lock")
        self.assertEqual(lane.journal_path(env), "/tmp/state-x/lanes/runs.jsonl")

    def test_slot_indexes_make_distinct_paths(self):
        env = {"KORAPY_STATE": "/tmp/state-x"}
        self.assertNotEqual(lane.slot_path("tests", 0, env), lane.slot_path("tests", 1, env))


class ResolveLane(unittest.TestCase):
    def test_the_tests_lane_defaults_to_three_slots(self):
        slots, wait_s = lane.resolve_lane("tests", {"lanes.tests": 3, "lanes.wait_s": 1800.0})
        self.assertEqual((slots, wait_s), (3, 1800.0))

    def test_a_configured_slot_count_wins(self):
        slots, _ = lane.resolve_lane("tests", {"lanes.tests": 5, "lanes.wait_s": 1800.0})
        self.assertEqual(slots, 5)

    def test_zero_slots_are_a_config_error(self):
        with self.assertRaises(lane.LaneError):
            lane.resolve_lane("tests", {"lanes.tests": 0, "lanes.wait_s": 1800.0})

    def test_a_negative_wait_is_a_config_error(self):
        with self.assertRaises(lane.LaneError):
            lane.resolve_lane("tests", {"lanes.tests": 3, "lanes.wait_s": -1.0})


class RunInLane(unittest.TestCase):
    def setUp(self):
        self.env = {"KORAPY_STATE": "/tmp/state-x"}
        self.flock = FakeFlock()
        self.clock = Clock()

    def drive(self, argv=("make", "check"), exit_code=0, slots=3, wait_s=60.0):
        seen = []
        result = lane.run_in_lane(
            "tests",
            list(argv),
            cwd="/tmp/work",
            env=self.env,
            slots=slots,
            wait_s=wait_s,
            run=runner(exit_code, seen),
            flock=self.flock.flock,
            release=self.flock.release,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
            now=1700000000.0,
            journal=lambda row: None,
        )
        return result, seen

    def test_a_free_slot_runs_at_once_with_no_wait(self):
        result, seen = self.drive()
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.waited_s, 0.0)
        self.assertEqual(seen, [(("make", "check"), "/tmp/work")])

    def test_the_command_exit_passes_through_unchanged(self):
        for code in (0, 1, 2, 3, 4, 42, 75):
            with self.subTest(code=code):
                result, _ = self.drive(exit_code=code)
                self.assertEqual(result.exit_code, code)

    def test_the_slot_releases_on_exit(self):
        self.drive()
        self.assertEqual(self.flock.held, {})
        self.assertEqual(self.flock.releases, 1)

    def test_a_busy_lane_with_no_wait_exits_75(self):
        for path in paths("tests", 1, self.env):
            self.flock.flock(path)
        with self.assertRaises(lane.LaneTimeout):
            self.drive(slots=1, wait_s=0.0)

    def test_a_waiter_takes_the_slot_a_dead_holder_frees(self):
        holder = self.flock.flock(paths("tests", 1, self.env)[0])
        self.assertIsNotNone(holder)
        # The holder dies without releasing: the kernel would drop its
        # flock, which the fake models by clearing the entry directly.
        del self.flock.held[paths("tests", 1, self.env)[0]]
        result, seen = self.drive(slots=1, wait_s=60.0)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(seen, [(("make", "check"), "/tmp/work")])

    def test_more_waiters_than_slots_queue_behind_one_slot(self):
        first = self.flock.flock(paths("tests", 1, self.env)[0])
        self.assertIsNotNone(first)
        # After two polls the first waiter finishes and frees the slot.
        polls = []
        real_sleep = self.clock.sleep

        def sleep(seconds):
            polls.append(seconds)
            if len(polls) == 2:
                self.flock.release(first)
            real_sleep(seconds)

        seen = []
        result = lane.run_in_lane(
            "tests",
            ["make", "check"],
            cwd="/tmp/work",
            env=self.env,
            slots=1,
            wait_s=60.0,
            run=runner(0, seen),
            flock=self.flock.flock,
            release=self.flock.release,
            sleep=sleep,
            monotonic=self.clock.monotonic,
            now=1700000000.0,
            journal=lambda row: None,
        )
        self.assertEqual(result.exit_code, 0)
        self.assertGreater(result.waited_s, 0.0)
        self.assertEqual(seen, [(("make", "check"), "/tmp/work")])

    def test_a_wait_past_the_deadline_raises_for_exit_75(self):
        for path in paths("tests", 1, self.env):
            self.flock.flock(path)
        try:
            self.drive(slots=1, wait_s=5.0)
        except lane.LaneTimeout as err:
            self.assertGreaterEqual(err.waited_s, 5.0)
            self.assertEqual(err.exit_code, 75)
        else:
            self.fail("a full lane past the deadline must raise LaneTimeout")

    def test_a_run_records_its_journal_row(self):
        rows = []
        seen = []
        lane.run_in_lane(
            "tests",
            ["make", "check"],
            cwd="/tmp/work",
            env=self.env,
            slots=3,
            wait_s=60.0,
            run=runner(0, seen),
            flock=self.flock.flock,
            release=self.flock.release,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
            now=1700000000.0,
            journal=rows.append,
        )
        (row,) = rows
        self.assertEqual(row["name"], "tests")
        self.assertEqual(row["exit"], 0)
        self.assertEqual(row["waited_s"], 0.0)
        self.assertGreaterEqual(row["duration_s"], 0.0)


class JournalStats(unittest.TestCase):
    def test_overlapping_runs_count_toward_concurrency(self):
        rows = [
            {"at": 1000.0, "waited_s": 0.0, "duration_s": 100.0},
            {"at": 1050.0, "waited_s": 0.0, "duration_s": 100.0},
            {"at": 1300.0, "waited_s": 0.0, "duration_s": 10.0},
        ]
        self.assertEqual(lane.max_concurrent(rows), 2)

    def test_day_stats_ignore_old_rows(self):
        rows = [
            {"at": 1000.0, "waited_s": 5.0, "duration_s": 100.0},
            {"at": 100000.0, "waited_s": 7.0, "duration_s": 50.0},
        ]
        stats = lane.day_stats(rows, now=100000.0)
        self.assertEqual(stats["runs"], 1)
        self.assertEqual(stats["max_wait_s"], 7.0)


class Readiness(unittest.TestCase):
    def base(self, **overrides):
        values = {
            "slots": 3,
            "runs": 10,
            "max_wait_s": 2.0,
            "max_concurrent": 1,
            "load_per_cpu": 0.4,
            "max_load_factor": 1.2,
            "total_cap": 8,
            "live": 3,
        }
        values.update(overrides)
        return lane.Capacity(**values)

    def test_a_quiet_host_can_carry_more(self):
        status, detail, fix = lane.readiness_verdict(self.base())
        self.assertEqual(status, "ok")
        self.assertIn("higher agent count", detail)
        self.assertEqual(fix, "")

    def test_a_hot_host_waits_for_the_load_to_drop(self):
        status, detail, _ = lane.readiness_verdict(self.base(load_per_cpu=2.5))
        self.assertEqual(status, "warn")
        self.assertIn("2.5", detail)

    def test_a_full_lane_reports_saturation(self):
        status, detail, _ = lane.readiness_verdict(self.base(max_concurrent=3, max_wait_s=90.0))
        self.assertEqual(status, "warn")
        self.assertIn("lane", detail)

    def test_unknown_load_never_blocks_the_verdict(self):
        status, _, _ = lane.readiness_verdict(self.base(load_per_cpu=None))
        self.assertEqual(status, "ok")


if __name__ == "__main__":
    unittest.main()
