"""Tests for korapy.gitrun: the argv, environment and failure contract.

Every seam that delegates here is pinned to the exact ``subprocess.run``
call it made with its own runner, so sharing the body changes nothing.
"""

import inspect
import os
import subprocess
import unittest
from unittest import mock

from korapy import budget, gitrun, leakcli, prose, syncli

ENV = {"PATH": "/bin", "GIT_DIR": "/outer/.git", "GIT_CONFIG_NOSYSTEM": "1"}
SCRUBBED = {"PATH": "/bin", "GIT_CONFIG_NOSYSTEM": "1"}

RAISING = {
    "gitrun.run": gitrun.run,
    "budget": budget._git,
    "prose": prose._git,
    "leakcli": inspect.signature(leakcli.collect).parameters["git"].default,
}
LOOKUPS = {"gitrun.run_or_none": gitrun.run_or_none, "syncli": syncli.git}

FAILURES = (
    FileNotFoundError("git"),
    PermissionError("git"),
    subprocess.TimeoutExpired(["git"], 1),
    subprocess.SubprocessError("git"),
)


class GitRunTest(unittest.TestCase):
    def check_call(self, seam, timeout):
        done = subprocess.CompletedProcess(["git"], 128, "", "fatal")
        with mock.patch.dict(os.environ, ENV, clear=True):
            with mock.patch.object(subprocess, "run", return_value=done) as run:
                self.assertIs(seam(["log", "-1"], "/work"), done)
        run.assert_called_once_with(
            ["git", "log", "-1"],
            cwd="/work",
            capture_output=True,
            text=True,
            env=SCRUBBED,
            timeout=timeout,
        )

    def test_each_seam_makes_its_pinned_call(self):
        for seams, timeout in ((RAISING, 60), (LOOKUPS, 30)):
            for name, seam in seams.items():
                with self.subTest(seam=name):
                    self.check_call(seam, timeout)

    def test_range_reads_raise_when_git_cannot_run(self):
        for name, seam in RAISING.items():
            for failure in FAILURES:
                with self.subTest(seam=name, failure=type(failure).__name__):
                    with mock.patch.object(subprocess, "run", side_effect=failure):
                        with self.assertRaises(type(failure)):
                            seam(["log"], "/work")

    def test_lookups_read_none_when_git_cannot_run(self):
        for name, seam in LOOKUPS.items():
            for failure in FAILURES:
                with self.subTest(seam=name, failure=type(failure).__name__):
                    with mock.patch.object(subprocess, "run", side_effect=failure):
                        self.assertIsNone(seam(["log"], "/work"))

    def test_an_unrelated_error_propagates_from_every_seam(self):
        for name, seam in (RAISING | LOOKUPS).items():
            with self.subTest(seam=name):
                with mock.patch.object(subprocess, "run", side_effect=ValueError("bad")):
                    with self.assertRaises(ValueError):
                        seam(["log"], "/work")


if __name__ == "__main__":
    unittest.main()
