"""`korapy lane run`: thin parser over the shared test lane.

Tests inject fake lane seams and temp dirs: no subprocess, no flock,
no state dir outside temp dirs.
"""

import argparse
import os
import tempfile
import unittest
from unittest import mock

from korapy import lane, lanecli, settings


def _sandbox(test):
    env = mock.patch.dict(os.environ)
    env.start()
    test.addCleanup(env.stop)
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        del os.environ[name]
    for name in list(settings.REGISTRY.values()):
        os.environ.pop(name.env, None)
    tmp = tempfile.TemporaryDirectory(prefix="korapy-lane-cli-")
    test.addCleanup(tmp.cleanup)
    test.tmp = os.path.realpath(tmp.name)
    for var in ("KORAPY_CONFIG", "KORAPY_STATE", "KORAPY_CACHE"):
        os.environ[var] = os.path.join(test.tmp, var.lower().replace("korapy_", ""))
    os.environ["HOME"] = os.path.join(test.tmp, "home")


def _args(command, name="tests", wait_s=None):
    return argparse.Namespace(lane_verb="run", name=name, wait_s=wait_s, command=list(command))


class FakeLane:
    def __init__(self, exit_code=0):
        self.exit_code = exit_code
        self.seen = []
        self.held = {}
        self.slept = []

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
                return
        raise AssertionError("releasing a lock the lane never held")

    def run(self, argv, cwd):
        self.seen.append((tuple(argv), cwd))
        return self.exit_code


class CmdRun(unittest.TestCase):
    tmp: str

    def setUp(self):
        _sandbox(self)
        self.fake = FakeLane()
        self.env = {k: v for k, v in os.environ.items() if k.startswith("KORAPY_")}

    def drive(self, *command, exit_code=0, **kwargs):
        self.fake.exit_code = exit_code
        return lanecli.cmd_run(
            _args(list(command), **kwargs),
            root=self.tmp,
            env=self.env,
            run=self.fake.run,
            flock=self.fake.flock,
            release=self.fake.release,
            sleep=self.fake.slept.append,
            monotonic=lambda: 1000.0,
            now=1700000000.0,
            journal=lambda row: None,
        )

    def test_a_run_passes_the_command_exit_through(self):
        for code in (0, 1, 3, 42):
            with self.subTest(code=code):
                self.assertEqual(self.drive("--", "make", "check", exit_code=code), code)

    def test_a_run_replays_an_inner_exit_outside_the_manifest_row(self):
        """`lane run` returns its command's exit unchanged.

        The manifest row lists [0, 4, 75] and carries
        `replays_inner`: an inner exit of 2 (a public code the row
        does not list) passes through as 2, and a replayed 75 is
        indistinguishable from a lane-wait 75.
        """
        from korapy import verbs

        row = next(entry for entry in verbs.VERBS if entry["name"] == "lane run")
        self.assertTrue(row["replays_inner"])
        self.assertNotIn(2, row["exit_codes"])
        for inner in (2, 75):
            with self.subTest(inner=inner):
                self.assertEqual(self.drive("--", "make", "check", exit_code=inner), inner)

    def test_a_run_reports_what_it_ran(self):
        import io
        from contextlib import redirect_stdout

        out = io.StringIO()
        with redirect_stdout(out):
            self.drive("--", "make", "check")
        self.assertIn("make check", out.getvalue())
        self.assertIn("exit 0", out.getvalue())

    def test_a_missing_command_is_usage(self):
        self.assertEqual(self.drive(), 4)

    def test_a_busy_lane_with_no_wait_exits_75(self):
        for index in range(3):
            self.fake.flock(lane.slot_path("tests", index, self.env))
        self.assertEqual(self.drive("--", "make", "check", wait_s="0"), 75)

    def test_a_bad_wait_is_usage(self):
        self.assertEqual(self.drive("--", "make", "check", wait_s="-2"), 4)
        self.assertEqual(self.drive("--", "make", "check", wait_s="soon"), 4)

    def test_a_non_plain_name_is_usage_and_runs_nothing(self):
        for name in ("a/b", ".", ".."):
            with self.subTest(name=name):
                before = len(self.fake.seen)
                self.assertEqual(self.drive("--", "make", "check", name=name), 4)
                self.assertEqual(len(self.fake.seen), before)


class Parser(unittest.TestCase):
    def test_lane_run_takes_a_lane_name(self):
        parser = argparse.ArgumentParser()
        sub = parser.add_subparsers()
        lanecli.add_parser(sub)
        args = parser.parse_args(["lane", "run", "--name", "tests", "--", "make", "check"])
        self.assertEqual(args.name, "tests")
        self.assertEqual(args.command, ["--", "make", "check"])


if __name__ == "__main__":
    unittest.main()
