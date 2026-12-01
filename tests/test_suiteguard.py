"""The suite guard's git shim: a local-path fast path, network neighbours refused.

The shell shim fast-paths git's network verbs when every operand is an
absolute local path, skipping the Python helper; anything else
(``https://``, ``git@``, ``ssh://``, ``host:path``, relative paths, remote
names, refspecs) still goes through the guard, which refuses the external
ones. Fakes only: the "real" git below is a stub or a real binary aimed at
temp dirs, and refused calls never reach past the guard.
"""

import os
import shutil
import stat
import subprocess
import tempfile
import unittest

from tests import suiteguard

NETWORK_REMOTES = (
    "https://example.com/acme/lib.git",
    "git@example.com:acme/lib.git",
    "ssh://example.com/acme/lib.git",
    "example.com:acme/lib.git",
)

#: argv that must take the fast path (exit 0 from the predicate harness).
LOCAL_ARGV = (
    ["clone", "-q", "/a/b.git", "/c/d"],
    ["clone", "/a/b.git", "/c/d"],
    ["clone", "/a/b.git"],
    ["fetch", "/a/b.git"],
    ["push", "/a/b.git"],
    ["pull", "/a/b.git"],
    ["ls-remote", "/a/b.git"],
    [
        "-c",
        "user.name=suite",
        "-c",
        "user.email=suite@korapy.invalid",
        "clone",
        "-q",
        "/a/b.git",
        "/c/d",
    ],
    ["-C", "/tmp/work", "clone", "/a/b.git", "/c/d"],
)

#: argv that must go through the guard (exit 1 from the predicate harness).
GUARDED_ARGV = (
    ["clone", "https://example.com/acme/lib.git", "/c/d"],
    ["clone", "git@example.com:acme/lib.git", "/c/d"],
    ["clone", "ssh://example.com/acme/lib.git", "/c/d"],
    ["clone", "example.com:acme/lib.git", "/c/d"],
    # file:// is local, but it is not an absolute path: the guard decides.
    ["clone", "file:///a/b.git", "/c/d"],
    ["clone", "../relative.git", "/c/d"],
    ["clone", "origin", "/c/d"],
    ["push", "-q", "origin", "main"],
    ["push", "/a/b.git", "HEAD:refs/heads/main"],
    ["push"],
    ["fetch", "origin"],
    ["pull"],
    ["ls-remote", "origin"],
    ["archive", "--remote=https://example.com/acme/lib.git", "HEAD"],
    ["submodule", "update", "--init"],
)


def real_git():
    """The real git binary, resolved outside the suite's shimmed PATH."""
    found = shutil.which("git", path=suiteguard._outside_guard_path())
    assert found is not None, "the suite needs a real git for local fixtures"
    return found


class FastPathPredicateTest(unittest.TestCase):
    """The shipped shell predicate routes local-only argv past the helper."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-guard-"))
        self.harness = os.path.join(self.tmp, "predicate.sh")
        with open(self.harness, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n" + suiteguard._LOCAL_ONLY_SH)
            handle.write('\n_korapy_git_local_only "$@"\n')
        os.chmod(
            self.harness,
            os.stat(self.harness).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
        )

    def verdict(self, argv):
        return subprocess.run([self.harness, *argv], capture_output=True, text=True).returncode

    def test_absolute_local_operands_take_the_fast_path(self):
        for argv in LOCAL_ARGV:
            with self.subTest(argv=argv):
                self.assertEqual(self.verdict(argv), 0)

    def test_neighbours_of_the_fast_path_go_through_the_guard(self):
        for argv in GUARDED_ARGV:
            with self.subTest(argv=argv):
                self.assertEqual(self.verdict(argv), 1)


class GitShimTest(unittest.TestCase):
    """The generated shim, end to end: local paths run, network refuses."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-guard-"))
        self.log = os.path.join(self.tmp, "calls.log")
        self.env = dict(os.environ)
        self.env["KORAPY_GUARD_TEST"] = self.id()

    def write_shim(self, real):
        path = os.path.join(self.tmp, "git")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n" + suiteguard._git_shim(self.log, real))
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path

    def write_stub(self):
        """A fake "real" git: logs each invocation, always succeeds."""
        calls = os.path.join(self.tmp, "stub-calls.log")
        path = os.path.join(self.tmp, "stub-git")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {calls}\nexit 0\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path, calls

    def test_the_shim_embeds_the_fast_path_before_the_helper(self):
        script = suiteguard._git_shim(self.log, "/usr/bin/git")
        self.assertIn("_korapy_git_local_only", script)
        self.assertIn("suiteguard.py", script)
        self.assertLess(script.index("_korapy_git_local_only"), script.index("suiteguard.py"))

    def test_absolute_operands_skip_the_python_helper(self):
        stub, calls = self.write_stub()
        shim = self.write_shim(stub)
        proc = subprocess.run(
            [shim, "fetch", "/a/b.git"],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0)
        with open(calls, encoding="utf-8") as handle:
            # One call, the fetch itself: no `remote get-url` probe first.
            self.assertEqual(handle.read().splitlines(), ["fetch /a/b.git"])
        self.assertEqual(suiteguard.read_offenders(self.log), [])

    def test_an_absolute_local_clone_runs_and_records_nothing(self):
        git = real_git()
        src = os.path.join(self.tmp, "src")
        subprocess.run([git, "init", "-q", "-b", "main", src], check=True, capture_output=True)
        subprocess.run(
            [
                git,
                "-c",
                "user.name=suite",
                "-c",
                "user.email=suite@korapy.invalid",
                "-c",
                "commit.gpgsign=false",
                "-C",
                src,
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "one",
            ],
            check=True,
            capture_output=True,
        )
        shim = self.write_shim(git)
        dest = os.path.join(self.tmp, "dest")
        proc = subprocess.run(
            [shim, "clone", "-q", src, dest],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.isdir(os.path.join(dest, ".git")))
        self.assertEqual(suiteguard.read_offenders(self.log), [])

    def test_network_neighbours_of_the_fast_path_are_refused(self):
        git = real_git()
        shim = self.write_shim(git)
        for index, remote in enumerate(NETWORK_REMOTES):
            with self.subTest(remote=remote):
                dest = os.path.join(self.tmp, f"dest-{index}")
                proc = subprocess.run(
                    [shim, "clone", "-q", remote, dest],
                    cwd=self.tmp,
                    env=self.env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("blocked", proc.stderr)
                self.assertFalse(os.path.exists(dest))
        offenders = suiteguard.read_offenders(self.log)
        self.assertEqual(len(offenders), len(NETWORK_REMOTES))
        for entry in offenders:
            self.assertIn(self.id(), entry)
