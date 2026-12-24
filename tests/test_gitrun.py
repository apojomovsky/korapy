"""Tests for korapy.gitrun: the argv, environment and failure contract.

Every seam that delegates here is pinned to the exact ``subprocess.run``
call it made with its own runner, so sharing the body changes nothing.
"""

import ast
import inspect
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from korapy import (
    budget,
    doctor,
    gc,
    gitrun,
    leakcli,
    mergesetup,
    mergeup,
    prose,
    push,
    syncli,
    takeoff,
    version,
    worktrees,
)

ENV = {"PATH": "/bin", "GIT_DIR": "/outer/.git", "GIT_CONFIG_NOSYSTEM": "1"}
CANNOT_RUN = (
    (FileNotFoundError(2, "No such file or directory", "git"), "cannot run git: No such file"),
    (PermissionError(13, "Permission denied", "git"), "cannot run git: Permission denied"),
    (subprocess.TimeoutExpired(["git"], 60), "git timed out after 60 seconds"),
)
SCRUBBED = {"PATH": "/bin", "GIT_CONFIG_NOSYSTEM": "1"}

RAISING: dict = {
    "gitrun.run": gitrun.run,
    "budget": budget._git,
    "prose": prose._git,
    "leakcli": inspect.signature(leakcli.collect).parameters["git"].default,
}
LOOKUPS: dict = {
    "gitrun.run_or_none": gitrun.run_or_none,
    "syncli": syncli.git,
    "doctor": doctor.production_git,
    "mergeup": mergeup._git,
    "mergesetup": mergesetup.production_git,
}
#: Seams that turn a git that cannot run into their module's own error.
TRANSLATING = {
    "gc": (gc.git, gc.GcError),
    "worktrees": (worktrees.git, worktrees.WorktreeError),
    "takeoff": (takeoff._git, takeoff.TakeoffError),
}

FAILURES = (
    FileNotFoundError("git"),
    PermissionError("git"),
    subprocess.TimeoutExpired(["git"], 1),
    subprocess.SubprocessError("git"),
)


def stub_git(answer):
    """Patch `subprocess.run` with a git whose output is bytes.

    `answer(args)` returns stdout bytes or a `(code, stdout, stderr)` triple,
    or an exception to raise. The bytes are decoded the way the caller asked
    `subprocess.run` to, so a strict caller fails here as it does on a host.
    """

    def fake(cmd, **kwargs):
        got = answer(cmd[1:])
        if isinstance(got, BaseException):
            raise got
        code, out, err = got if isinstance(got, tuple) else (0, got, b"")
        rule = (kwargs.get("encoding") or "utf-8", kwargs.get("errors") or "strict")
        return subprocess.CompletedProcess(cmd, code, out.decode(*rule), err.decode(*rule))

    return mock.patch.object(subprocess, "run", side_effect=fake)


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
            encoding="utf-8",
            errors="replace",
            env=SCRUBBED,
            timeout=timeout,
        )

    def test_each_seam_makes_its_pinned_call(self):
        translating = {name: seam for name, (seam, _) in TRANSLATING.items()}
        for seams, timeout in ((RAISING, 60), (LOOKUPS, 30), (translating, 300)):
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

    def test_translating_seams_raise_their_own_one_line_error(self):
        for name, (seam, error) in TRANSLATING.items():
            for failure, reason in CANNOT_RUN:
                with self.subTest(seam=name, failure=type(failure).__name__):
                    with mock.patch.object(subprocess, "run", side_effect=failure):
                        with self.assertRaisesRegex(error, f"^git log in /work: {reason}") as got:
                            seam(["log"], "/work")
                    self.assertNotIn("\n", str(got.exception))

    def test_an_unrelated_error_propagates_from_every_seam(self):
        for name, seam in (RAISING | LOOKUPS).items():
            with self.subTest(seam=name):
                with mock.patch.object(subprocess, "run", side_effect=ValueError("bad")):
                    with self.assertRaises(ValueError):
                        seam(["log"], "/work")

    def test_no_seam_raises_on_undecodable_output(self):
        translating = {name: seam for name, (seam, _) in TRANSLATING.items()}
        for name, seam in (translating | RAISING | LOOKUPS).items():
            with self.subTest(seam=name):
                with stub_git(lambda args: (1, b"caf\xe9 ok\n", b"b\xe9d\n")):
                    proc = seam(["log"], "/work")
                self.assertEqual((proc.stdout, proc.stderr), ("caf\ufffd ok\n", "b\ufffdd\n"))

    def test_push_decodes_by_the_one_rule_and_reports_a_git_that_cannot_run(self):
        with stub_git(lambda args: (1, b"caf\xe9\n", b"hook: b\xe9d\n")):
            proc = push.default_run(["git", "-C", "/work", "push"])
        self.assertEqual((proc.stdout, proc.stderr), ("caf\ufffd\n", "hook: b\ufffdd\n"))
        for failure in FAILURES:
            with mock.patch.object(subprocess, "run", side_effect=failure):
                self.assertEqual(push.default_run(["git", "status"]).returncode, 127)

    def test_the_build_commit_is_unknown_when_git_cannot_answer(self):
        for failure in FAILURES:
            with mock.patch.object(subprocess, "run", side_effect=failure):
                self.assertIsNone(version.run_git_head("/work"))
        with stub_git(lambda args: (128, b"", b"fatal: caf\xe9")):
            self.assertIsNone(version.run_git_head("/work"))

    def test_the_remote_base_read_never_tracebacks(self):
        with stub_git(lambda args: (128, b"", b"fatal: caf\xe9")):
            with self.assertRaisesRegex(takeoff.LsRemoteError, "caf\ufffd"):
                takeoff.production_ls_remote("main", "/work")
        for failure, reason in CANNOT_RUN:
            with mock.patch.object(subprocess, "run", side_effect=failure):
                with self.assertRaisesRegex(takeoff.LsRemoteError, reason):
                    takeoff.production_ls_remote("main", "/work")


class OneRunnerTest(unittest.TestCase):
    def test_only_gitrun_starts_git(self):
        """The packaged commit-msg hook has no `.py` name: it runs without korapy."""
        found = []
        root = Path(gitrun.__file__).parent
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                owner = getattr(node.func, "value", None)
                argv = node.args[0]
                if getattr(owner, "id", "") != "subprocess" or not isinstance(argv, ast.List):
                    continue
                if argv.elts and getattr(argv.elts[0], "value", None) == "git":
                    found.append(path.relative_to(root).as_posix())
        self.assertEqual(found, ["gitrun.py"])


class ExactNameTest(unittest.TestCase):
    def test_a_name_that_lost_bytes_is_not_exact(self):
        for name, exact in (
            ("feat/5-caf\u00e9", True),
            ("/w/plain", True),
            ("caf\ufffd", False),
            (os.fsdecode(b"caf\xe9"), False),
        ):
            with self.subTest(name=ascii(name)):
                self.assertEqual(gitrun.is_exact(name), exact)

    def test_a_shown_name_always_encodes(self):
        self.assertEqual(gitrun.shown(os.fsdecode(b"/w/caf\xe9")), "/w/caf\ufffd")
        self.assertEqual(gitrun.shown("/w/caf\u00e9"), "/w/caf\u00e9")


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
