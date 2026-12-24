"""The shared test lane: one of N slots per lane, queued, with proof.

`korapy lane run --name tests -- CMD` takes one of the lane's slots
(lock files under the state dir, released on exit or a dead holder)
and runs the command, waiting in a queue otherwise. Exit codes pass
through; a wait past the deadline exits 75. Every run appends one
journal row the doctor's readiness row reads.
"""

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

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

    def test_the_setting_and_the_flag_share_one_wait_check(self):
        bad = (float("nan"), float("inf"), float("-inf"), -1, 10**400, True, "5", None)
        for value in bad:
            with self.subTest(value=value):
                with self.assertRaises(lane.LaneError) as direct:
                    lane.wait_seconds(value, "lanes.wait_s")
                with self.assertRaises(lane.LaneError) as setting:
                    lane.resolve_lane("tests", {"lanes.tests": 3, "lanes.wait_s": value})
                self.assertEqual(str(direct.exception), str(setting.exception))
        self.assertEqual(lane.wait_seconds(0, "--wait-s"), 0.0)
        self.assertEqual(lane.wait_seconds(0.5, "--wait-s"), 0.5)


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

    def test_the_last_poll_sleeps_only_the_wait_left(self):
        for wait_s, sleeps in ((0.5, [0.5]), (2.25, [1.0, 1.0, 0.25]), (2.0, [1.0, 1.0])):
            with self.subTest(wait_s=wait_s):
                self.clock = Clock()
                self.flock = FakeFlock()
                for path in paths("tests", 1, self.env):
                    self.flock.flock(path)
                with self.assertRaises(lane.LaneTimeout) as ctx:
                    self.drive(slots=1, wait_s=wait_s)
                self.assertEqual(self.clock.sleeps, sleeps)
                self.assertEqual(ctx.exception.waited_s, wait_s)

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

    def test_the_journal_appends_while_the_slot_is_still_held(self):
        held_at_append = []
        seen = []

        def journal(row):
            held_at_append.append(list(self.flock.held))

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
            journal=journal,
        )
        (held,) = held_at_append
        self.assertEqual(len(held), 1)
        self.assertIn(held[0], paths("tests", 3, self.env))
        self.assertEqual(self.flock.held, {})

    def test_a_failing_journal_warns_and_keeps_the_command_exit(self):
        def failing(row):
            raise OSError("state dir full")

        for exit_code in (0, 3):
            with self.subTest(exit_code=exit_code):
                warned = io.StringIO()
                with contextlib.redirect_stderr(warned):
                    result = lane.run_in_lane(
                        "tests",
                        ["make", "check"],
                        cwd="/tmp/work",
                        env=self.env,
                        slots=3,
                        wait_s=60.0,
                        run=runner(exit_code, []),
                        flock=self.flock.flock,
                        release=self.flock.release,
                        sleep=self.clock.sleep,
                        monotonic=self.clock.monotonic,
                        now=1700000000.0,
                        journal=failing,
                    )
                self.assertEqual(result.exit_code, exit_code)
                self.assertIn("journal append failed", warned.getvalue())
                self.assertEqual(self.flock.held, {})


class AppendJournalTrim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-journal-")
        self.addCleanup(self.tmp.cleanup)
        self.env = {"KORAPY_STATE": self.tmp.name}

    def test_rows_older_than_a_day_trim_on_append(self):
        now = 1700000000.0
        lane.append_journal({"at": now - lane.DAY_S - 1.0, "name": "tests"}, self.env)
        lane.append_journal({"at": now - 10.0, "name": "tests"}, self.env)
        lane.append_journal({"at": now, "name": "tests"}, self.env)
        self.assertEqual(
            [row["at"] for row in lane.read_journal(self.env)],
            [now - 10.0, now],
        )

    def test_a_row_on_the_window_edge_is_kept(self):
        now = 1700000000.0
        lane.append_journal({"at": now - lane.DAY_S, "name": "tests"}, self.env)
        lane.append_journal({"at": now, "name": "tests"}, self.env)
        self.assertEqual(len(lane.read_journal(self.env)), 2)

    def test_timeless_and_unparseable_lines_survive_the_trim(self):
        path = lane.journal_path(self.env)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
            handle.write(json.dumps({"name": "tests"}) + "\n")
        lane.append_journal({"at": 1700000000.0, "name": "tests"}, self.env)
        rows = lane.read_journal(self.env)
        self.assertEqual(len(rows), 2)
        self.assertNotIn("at", rows[0])


class AppendJournalRace(unittest.TestCase):
    """Finishes on distinct slots share one journal: no append loses a row.

    The slot locks serialize same-slot successors, but cross-slot
    finishes append concurrently, so the journal read, trim and rewrite
    must hold the one journal lock shared across slots.
    """

    def test_the_journal_lock_lives_beside_the_journal(self):
        env = {"KORAPY_STATE": "/tmp/state-x"}
        self.assertEqual(lane.journal_lock_path(env), "/tmp/state-x/lanes/journal.lock")

    def test_concurrent_appends_on_distinct_slots_lose_no_row(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-journal-race-")
        self.addCleanup(tmp.cleanup)
        env = {"KORAPY_STATE": tmp.name}
        now = 1700000000.0
        errors = []

        def append_many(worker):
            try:
                for index in range(25):
                    lane.append_journal({"at": now, "name": f"worker-{worker}-{index}"}, env)
            except Exception as err:  # noqa: BLE001 - collected and re-raised below
                errors.append(err)

        threads = [threading.Thread(target=append_many, args=(worker,)) for worker in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        names = sorted(row["name"] for row in lane.read_journal(env) if isinstance(row, dict))
        self.assertEqual(
            names,
            sorted(f"worker-{worker}-{index}" for worker in range(4) for index in range(25)),
        )


class LaneDirModes(unittest.TestCase):
    def test_append_journal_creates_the_state_tree_owner_only_under_a_permissive_umask(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-modes-")
        self.addCleanup(tmp.cleanup)
        env = {"KORAPY_STATE": os.path.join(tmp.name, "state")}
        old = os.umask(0o022)
        try:
            lane.append_journal({"at": 1700000000.0, "name": "tests"}, env)
        finally:
            os.umask(old)
        for part in (os.path.join(tmp.name, "state"), lane.lane_dir(env)):
            with self.subTest(part=part):
                self.assertEqual(os.stat(part).st_mode & 0o777, 0o700)

    def test_live_flock_creates_parent_dirs_owner_only_under_a_permissive_umask(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-flock-")
        self.addCleanup(tmp.cleanup)
        env = {"KORAPY_STATE": os.path.join(tmp.name, "state")}
        path = lane.slot_path("tests", 0, env)
        old = os.umask(0o022)
        try:
            handle = lane.live_flock(path)
        finally:
            os.umask(old)
        self.assertIsNotNone(handle)
        self.addCleanup(lane.live_release, handle)
        for part in (os.path.join(tmp.name, "state"), lane.lane_dir(env)):
            with self.subTest(part=part):
                self.assertEqual(os.stat(part).st_mode & 0o777, 0o700)

    def test_live_flock_refuses_a_second_holder_until_release(self):
        with tempfile.TemporaryDirectory(prefix="korapy-lane-flock-") as tmp:
            path = os.path.join(tmp, "slot.lock")
            first = lane.live_flock(path)
            self.assertIsNotNone(first)
            self.assertIsNone(lane.live_flock(path))
            lane.live_release(first)
            again = lane.live_flock(path)
            self.assertIsNotNone(again)
            lane.live_release(again)

    def test_live_flock_closes_the_handle_when_locking_fails(self):
        # The suite guard fails this test when the file stays open.
        with tempfile.TemporaryDirectory(prefix="korapy-lane-flock-") as tmp:
            with mock.patch.object(lane.fcntl, "flock", side_effect=OSError("no locks")):
                with self.assertRaisesRegex(OSError, "no locks"):
                    lane.live_flock(os.path.join(tmp, "slot.lock"))

    def test_live_flock_with_a_bare_filename_locks_in_the_working_directory(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-flock-cwd-")
        self.addCleanup(tmp.cleanup)
        old_cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, old_cwd)
        handle = lane.live_flock("bare.lock")
        self.assertIsNotNone(handle)
        self.addCleanup(lane.live_release, handle)
        self.assertTrue(os.path.isfile(os.path.join(tmp.name, "bare.lock")))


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


class UseLane(unittest.TestCase):
    """The lane is opt-in: only `LANE=1` / `KORAPY_LANE=1` queues.

    The one resolver every recipe and `korapy lane run` reads: the
    make variable wins over the environment, `LANE=0` forces no lane,
    and the default (neither set) runs at once.
    """

    def test_no_switch_runs_at_once(self):
        self.assertFalse(lane.use_lane({}))
        self.assertFalse(lane.use_lane({"KORAPY_STATE": "/tmp/s"}))

    def test_either_switch_queues(self):
        self.assertTrue(lane.use_lane({"LANE": "1"}))
        self.assertTrue(lane.use_lane({"KORAPY_LANE": "1"}))

    def test_the_make_variable_wins_over_the_environment(self):
        self.assertTrue(lane.use_lane({"LANE": "1", "KORAPY_LANE": "0"}))
        self.assertFalse(lane.use_lane({"LANE": "0", "KORAPY_LANE": "1"}))

    def test_only_one_opts_in(self):
        for value in ("0", "", "yes", "true", "2"):
            with self.subTest(value=value):
                self.assertFalse(lane.use_lane({"LANE": value}))
                self.assertFalse(lane.use_lane({"KORAPY_LANE": value}))


class UnmarkedUnits(unittest.TestCase):
    """Units whose launch env lacks the switch run outside the lane."""

    def test_marked_units_are_not_named(self):
        envs = {
            "korapy-agent-a-1": "KORAPY_AGENT=1 KORAPY_LANE=1 KORAPY_PROJECT=a",
            "korapy-agent-b-2": "PATH=/usr/bin KORAPY_LANE=1",
        }
        self.assertEqual(lane.unmarked_units(envs), [])

    def test_unmarked_units_are_named_sorted(self):
        envs = {
            "korapy-agent-b-2": "KORAPY_AGENT=1",
            "korapy-agent-a-1": "",
        }
        self.assertEqual(lane.unmarked_units(envs), ["korapy-agent-a-1", "korapy-agent-b-2"])

    def test_a_longer_value_is_not_a_match(self):
        self.assertEqual(lane.unmarked_units({"u": "KORAPY_LANE=10"}), ["u"])
        self.assertEqual(lane.unmarked_units({"u": "KORAPY_LANE=1"}), [])

    def test_no_text_reads_unmarked(self):
        self.assertEqual(lane.unmarked_units(None), [])
        self.assertEqual(lane.unmarked_units({}), [])


if __name__ == "__main__":
    unittest.main()
