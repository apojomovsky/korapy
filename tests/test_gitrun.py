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
CANNOT_RUN = (
    (FileNotFoundError(2, "No such file or directory", "git"), "cannot run git: No such file"),
    (PermissionError(13, "Permission denied", "git"), "cannot run git: Permission denied"),
    (subprocess.TimeoutExpired(["git"], 60), "git timed out after 60 seconds"),
)
SCRUBBED = {"PATH": "/bin", "GIT_CONFIG_NOSYSTEM": "1"}

RAISING = {
    "gitrun.run": gitrun.run,
    "budget": budget._git,
    "prose": prose._git,
    "leakcli": inspect.signature(leakcli.collect).parameters["git"].default,
}
#: Every character but the newline that ends a line for `str.splitlines` or for
#: text-mode reads. Each is content to git, so each is content to a gate.
NOT_NEWLINES = "\x0b\x0c\r\x1c\x1d\x1e\x1f\x85\u2028\u2029"

#: The ones `str.splitlines` ends a line at.
SEPARATORS = NOT_NEWLINES.replace("\x1f", "")

LOOKUPS = {"gitrun.run_or_none": gitrun.run_or_none, "syncli": syncli.git}

FAILURES = (
    FileNotFoundError("git"),
    PermissionError("git"),
    subprocess.TimeoutExpired(["git"], 1),
    subprocess.SubprocessError("git"),
)


def stub_git(answer):
    """Patch `subprocess.run` with a git whose output is bytes.

    `answer(args)` returns stdout bytes or a `(code, stdout, stderr)` triple,
    or an exception to raise. A caller that asks `subprocess.run` for text gets
    what a host gives it: decoded by its rule, every CR turned into a newline.
    """

    def fake(cmd, **kwargs):
        got = answer(cmd[1:])
        if isinstance(got, BaseException):
            raise got
        code, out, err = got if isinstance(got, tuple) else (0, got, b"")
        if kwargs.get("text") or kwargs.get("encoding") or kwargs.get("errors"):
            rule = (kwargs.get("encoding") or "utf-8", kwargs.get("errors") or "strict")
            out, err = (
                raw.decode(*rule).replace("\r\n", "\n").replace("\r", "\n") for raw in (out, err)
            )
        return subprocess.CompletedProcess(cmd, code, out, err)

    return mock.patch.object(subprocess, "run", side_effect=fake)


class GitRunTest(unittest.TestCase):
    def check_call(self, seam, timeout):
        done = subprocess.CompletedProcess(["git"], 128, b"", b"fatal")
        with mock.patch.dict(os.environ, ENV, clear=True):
            with mock.patch.object(subprocess, "run", return_value=done) as run:
                proc = seam(["log", "-1"], "/work")
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (128, "", "fatal"))
        run.assert_called_once_with(
            ["git", "log", "-1"],
            cwd="/work",
            capture_output=True,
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

    def test_no_seam_raises_on_undecodable_output(self):
        for name, seam in (RAISING | LOOKUPS).items():
            with self.subTest(seam=name):
                with stub_git(lambda args: (1, b"caf\xe9 ok\n", b"b\xe9d\n")):
                    proc = seam(["log"], "/work")
                self.assertEqual((proc.stdout, proc.stderr), ("caf\ufffd ok\n", "b\ufffdd\n"))

    def test_every_seam_keeps_each_character_git_printed(self):
        text = f"a{NOT_NEWLINES}b\r\nc\n"
        for name, seam in (RAISING | LOOKUPS).items():
            with self.subTest(seam=name):
                with stub_git(lambda args: text.encode()):
                    self.assertEqual(seam(["log"], "/work").stdout, text)


class LinesTest(unittest.TestCase):
    def test_only_a_newline_ends_a_line(self):
        for char in NOT_NEWLINES:
            with self.subTest(char=ascii(char)):
                self.assertEqual(gitrun.lines(f"a{char}b\nc"), [f"a{char}b", "c"])

    def test_the_cr_of_a_crlf_is_not_part_of_the_line(self):
        self.assertEqual(gitrun.lines("a\r\nb\r\n\r\nc\r"), ["a", "b", "", "c"])

    def test_a_final_newline_opens_no_line(self):
        self.assertEqual(gitrun.lines(""), [])
        self.assertEqual(gitrun.lines("\n"), [""])
        self.assertEqual(gitrun.lines("a\n"), ["a"])
        self.assertEqual(gitrun.lines("a\n\n"), ["a", ""])


class ReadTest(unittest.TestCase):
    """`read` and `attempt`: the one translation of a failed git read."""

    def test_a_git_that_cannot_run_raises_the_callers_error(self):
        class GateError(Exception):
            pass

        for reader in (gitrun.read, gitrun.attempt):
            for failure, reason in CANNOT_RUN:
                with self.subTest(reader=reader.__name__, failure=type(failure).__name__):
                    git = mock.Mock(side_effect=failure)
                    with self.assertRaisesRegex(gitrun.GitError, f"^cannot look: {reason}"):
                        reader(git, ["log"], "/work", "cannot look")
                    with self.assertRaisesRegex(GateError, f"^cannot look: {reason}"):
                        reader(git, ["log"], "/work", "cannot look", GateError)

    def test_a_nonzero_exit_fails_a_read_on_one_line(self):
        for code, stderr, reason in (
            (
                128,
                "fatal: bad revision\nhint: look again\n",
                "fatal: bad revision hint: look again",
            ),
            (3, "", "git exited with status 3"),
            (-9, "", "git was killed by signal 9"),
        ):
            with self.subTest(code=code):
                done = subprocess.CompletedProcess(["git"], code, "half", stderr)
                git = mock.Mock(return_value=done)
                with self.assertRaises(gitrun.GitError) as caught:
                    gitrun.read(git, ["log"], "/work", "cannot look")
                self.assertEqual(str(caught.exception), f"cannot look: {reason}")
                self.assertIs(gitrun.attempt(git, ["log"], "/work", "cannot look"), done)


if __name__ == "__main__":
    unittest.main()
