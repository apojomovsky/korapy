"""The `korapy pause` verb and the unified `korapy resume` verb. Fakes only.

The pause files live in temporary directories, never the real state
dir. The clock is injected; no units, no tracker, no subprocess. The
bare-resume tests never touch the launch seams: the fake seams raise
on any use.
"""

import argparse
import io
import os
import tempfile
import unittest
from unittest import mock

from korapy import freeze, launch, launchcli, pausecli, prompts


def files(tmp):
    return {
        "pause_file": os.path.join(tmp, "drive.pause"),
        "hard_pause_file": os.path.join(tmp, "drive.pause.hard"),
        "freeze_file": os.path.join(tmp, "drive.freeze"),
    }


def pause_args(hard=False, reason="", status=False):
    return argparse.Namespace(hard=hard, reason=reason, status=status)


class PauseVerbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def run_pause(self, args, now=4600.0):
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_pause(args, now=now, out=out, err=err, **self.paths)
        return code, out.getvalue(), err.getvalue()

    def read(self, name):
        with open(self.paths[name], encoding="utf-8") as handle:
            return handle.read()

    def test_pause_holds_soft_with_the_reason(self):
        code, out, _ = self.run_pause(pause_args(reason="operator break"))
        self.assertEqual(code, 0)
        self.assertIn("paused: operator break", out)
        self.assertEqual(self.read("pause_file"), "operator break\n")
        self.assertFalse(os.path.exists(self.paths["hard_pause_file"]))

    def test_pause_hard_holds_hard(self):
        code, out, _ = self.run_pause(pause_args(hard=True, reason="protect the budget"))
        self.assertEqual(code, 0)
        self.assertIn("hard paused: protect the budget", out)
        self.assertEqual(self.read("hard_pause_file"), "protect the budget\n")
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_pause_without_a_reason_still_holds(self):
        code, out, _ = self.run_pause(pause_args())
        self.assertEqual(code, 0)
        self.assertIn("paused: paused by operator", out)
        self.assertTrue(os.path.exists(self.paths["pause_file"]))

    def test_status_with_other_flags_is_a_usage_error(self):
        code, _, err = self.run_pause(pause_args(hard=True, status=True))
        self.assertEqual(code, 4)
        self.assertIn("--status", err)

    def test_status_with_nothing_standing_reports_not_paused(self):
        code, out, _ = self.run_pause(pause_args(status=True))
        self.assertEqual(code, 0)
        self.assertIn("not paused", out)

    def test_status_names_the_soft_pause(self):
        self.run_pause(pause_args(reason="operator break"), now=1000.0)
        os.utime(self.paths["pause_file"], (1000.0, 1000.0))
        code, out, _ = self.run_pause(pause_args(status=True), now=4600.0)
        self.assertEqual(code, 0)
        self.assertIn("paused: operator break", out)
        self.assertNotIn("hard", out)
        self.assertIn("since", out)

    def test_status_names_the_hard_pause(self):
        self.run_pause(pause_args(hard=True, reason="protect the budget"), now=1000.0)
        os.utime(self.paths["hard_pause_file"], (1000.0, 1000.0))
        code, out, _ = self.run_pause(pause_args(status=True), now=4600.0)
        self.assertEqual(code, 0)
        self.assertIn("hard paused: protect the budget", out)
        self.assertIn("since", out)

    def test_status_names_a_freeze(self):
        freeze.write_freeze(
            self.paths["freeze_file"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        code, out, _ = self.run_pause(pause_args(status=True), now=4600.0)
        self.assertEqual(code, 0)
        self.assertIn("frozen: sweep", out)


class ResumeVerbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-resume-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def run_resume(self):
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_resume(argparse.Namespace(), out=out, err=err, **self.paths)
        return code, out.getvalue(), err.getvalue()

    def write(self, name, text):
        with open(self.paths[name], "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_resume_clears_a_soft_pause(self):
        self.write("pause_file", "operator break\n")
        code, out, _ = self.run_resume()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_resume_clears_a_hard_pause(self):
        self.write("hard_pause_file", "protect the budget\n")
        code, out, _ = self.run_resume()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertIn("hard", out)
        self.assertFalse(os.path.exists(self.paths["hard_pause_file"]))

    def test_resume_with_nothing_standing_is_nothing_to_do(self):
        code, out, _ = self.run_resume()
        self.assertEqual(code, 1)
        self.assertIn("not paused", out)

    def test_resume_keeps_a_freeze_owned_pause(self):
        freeze.write_freeze(
            self.paths["freeze_file"], reason="sweep", until=[], now=1000.0, owned_pause=True
        )
        self.write("pause_file", "frozen: sweep\n")
        code, _, err = self.run_resume()
        self.assertEqual(code, 1)
        self.assertIn("freeze end", err)
        self.assertTrue(os.path.exists(self.paths["pause_file"]))

    def test_resume_clears_beside_a_freeze_and_names_it(self):
        freeze.write_freeze(
            self.paths["freeze_file"], reason="sweep", until=[], now=1000.0, owned_pause=False
        )
        self.write("pause_file", "operator break\n")
        code, out, err = self.run_resume()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertIn("freeze", err)
        self.assertFalse(os.path.exists(self.paths["pause_file"]))


class VerbErrorTest(unittest.TestCase):
    """The verb-level error branches read as usage errors, never tracebacks.

    The pure-function failures are pinned in `test_pause.py`; these pin
    the mapping at the verb, including the blanket production-files
    handler and the corrupt-freeze hand recovery.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pause-errors-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def run_pause(self, args, **over):
        params = dict(self.paths)
        params.update(over)
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_pause(args, now=4600.0, out=out, err=err, **params)
        return code, out.getvalue(), err.getvalue()

    def run_resume(self, **over):
        params = dict(self.paths)
        params.update(over)
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_resume(argparse.Namespace(), out=out, err=err, **params)
        return code, out.getvalue(), err.getvalue()

    def live_pause(self, args):
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_pause(args, now=4600.0, out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def live_resume(self):
        out, err = io.StringIO(), io.StringIO()
        code = pausecli.cmd_resume(argparse.Namespace(), out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def write(self, name, text):
        with open(self.paths[name], "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_pause_path_error_is_a_usage_error(self):
        from korapy import paths

        problem = paths.PathError("state dir misconfigured")
        with mock.patch("korapy.drivestate.pause_path", side_effect=problem):
            code, _, err = self.live_pause(pause_args(reason="operator break"))
        self.assertEqual(code, 4)
        self.assertIn("korapy pause: state dir misconfigured", err)

    def test_pause_write_failure_is_a_usage_error(self):
        with mock.patch("korapy.pause.write_pause", side_effect=OSError("denied")):
            code, _, err = self.run_pause(pause_args(reason="operator break"))
        self.assertEqual(code, 4)
        self.assertIn("cannot hold the loop", err)

    def test_status_on_a_corrupt_freeze_is_a_usage_error(self):
        self.write("freeze_file", "{not json")
        code, _, err = self.run_pause(pause_args(status=True))
        self.assertEqual(code, 4)
        self.assertIn("korapy pause: ", err)

    def test_resume_on_a_corrupt_freeze_names_the_hand_recovery(self):
        self.write("freeze_file", "{not json")
        self.write("pause_file", "operator break\n")
        code, _, err = self.run_resume()
        self.assertEqual(code, 4)
        self.assertIn("korapy resume: ", err)
        self.assertIn("run `korapy resume` again", err)
        self.assertTrue(os.path.exists(self.paths["pause_file"]))

    def test_resume_clear_failure_is_a_usage_error(self):
        with mock.patch("korapy.pause.clear_pauses", side_effect=OSError("denied")):
            code, _, err = self.run_resume()
        self.assertEqual(code, 4)
        self.assertIn("cannot clear the pause", err)

    def test_resume_path_error_is_a_usage_error(self):
        from korapy import paths

        problem = paths.PathError("state dir misconfigured")
        with mock.patch("korapy.drivestate.pause_path", side_effect=problem):
            code, _, err = self.live_resume()
        self.assertEqual(code, 4)
        self.assertIn("korapy resume: state dir misconfigured", err)


class UnifiedResumeTest(unittest.TestCase):
    """Bare `korapy resume` clears a pause; with REPO N it resumes a session.

    One verb, decided by the positionals: no ticket means the pause
    path, which never touches the launch seams below (they raise on
    any use). A ticket without its number, or a session resume
    without `--message`, fails closed instead of guessing.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-unified-resume-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def dead_seams(self):
        def dead(*args, **kwargs):
            raise AssertionError("bare resume must not touch the launch seams")

        return launchcli.Seams(list_fn=dead, run=dead, stop_fn=dead, host_ledger_fn=dead)

    def bare_args(self, **over):
        params = {
            "repo": None,
            "number": None,
            "message": None,
            "model": None,
            "runtime": None,
            "profile": None,
            "role": prompts.DEFAULT_ROLE,
            "root": None,
        }
        params.update(over)
        return argparse.Namespace(**params)

    def run_bare(self, args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = launchcli.cmd_resume(args, self.dead_seams(), **self.paths)
        return code, out.getvalue(), err.getvalue()

    def write(self, name, text):
        with open(self.paths[name], "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_bare_resume_clears_a_soft_pause(self):
        self.write("pause_file", "operator break\n")
        code, out, _ = self.run_bare(self.bare_args())
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_bare_resume_clears_a_hard_pause(self):
        self.write("hard_pause_file", "protect the budget\n")
        code, out, _ = self.run_bare(self.bare_args())
        self.assertEqual(code, 0)
        self.assertIn("hard", out)
        self.assertFalse(os.path.exists(self.paths["hard_pause_file"]))

    def test_bare_resume_with_nothing_standing_is_nothing_to_do(self):
        code, out, _ = self.run_bare(self.bare_args())
        self.assertEqual(code, 1)
        self.assertIn("not paused", out)

    def test_bare_resume_refuses_session_flags(self):
        for flag in ("message", "model", "runtime", "profile", "root"):
            with self.subTest(flag=flag):
                with self.assertRaises(launch.LaunchError):
                    launchcli.cmd_resume(
                        self.bare_args(**{flag: "x"}), self.dead_seams(), **self.paths
                    )

    def test_bare_resume_refuses_a_non_default_role(self):
        other = next(r for r in prompts.ROLES if r != prompts.DEFAULT_ROLE)
        with self.assertRaises(launch.LaunchError):
            launchcli.cmd_resume(self.bare_args(role=other), self.dead_seams(), **self.paths)

    def test_a_ticket_without_its_number_fails_closed(self):
        with self.assertRaises(launch.LaunchError):
            launchcli.cmd_resume(
                self.bare_args(repo="lib", message="go on"),
                self.dead_seams(),
                **self.paths,
            )

    def test_a_session_resume_without_a_message_fails_closed(self):
        with self.assertRaises(launch.LaunchError):
            launchcli.cmd_resume(
                self.bare_args(repo="lib", number=5),
                self.dead_seams(),
                **self.paths,
            )

    def test_the_parser_accepts_both_shapes(self):
        parser = argparse.ArgumentParser(prog="korapy")
        sub = parser.add_subparsers(dest="command", required=True)
        launchcli.add_parser(sub, self.dead_seams())
        bare = parser.parse_args(["resume"])
        self.assertIsNone(bare.repo)
        self.assertIsNone(bare.number)
        self.assertIsNone(bare.message)
        session = parser.parse_args(["resume", "lib", "5", "--message", "go on"])
        self.assertEqual((session.repo, session.number, session.message), ("lib", 5, "go on"))


if __name__ == "__main__":
    unittest.main()
