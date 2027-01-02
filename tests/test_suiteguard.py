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
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import warnings
from unittest import mock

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


class ToolShimTest(unittest.TestCase):
    """A blocked tool names its variables and never shows a value."""

    SPELLINGS = (
        ["--setenv=FAKE_NAME=fake-value"],
        ["--setenv", "FAKE_NAME=fake-value"],
        ["-E", "FAKE_NAME=fake-value"],
        ["--setenv=FAKE_NAME=one\nfake-value"],
    )

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-guard-"))
        self.log = os.path.join(self.tmp, "calls.log")
        self.shim = os.path.join(self.tmp, "systemd-run")

    def call(self, argv):
        """stderr, the run log and the failure report of one blocked call."""
        suiteguard._write_script(self.shim, suiteguard._tool_shim("systemd-run", self.log))
        proc = subprocess.run([self.shim, *argv], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        with open(self.log, encoding="utf-8") as handle:
            log = handle.read()
        os.unlink(self.log)
        report = suiteguard._failure_message(log.splitlines())
        return {"stderr": proc.stderr, "log": log, "report": report}

    def test_a_blocked_call_shows_the_name_and_never_the_value(self):
        for spelling in self.SPELLINGS:
            for where, text in self.call(["--user", *spelling, "make"]).items():
                with self.subTest(spelling=spelling[0], where=where):
                    self.assertIn("systemd-run --user", text)
                    self.assertIn("FAKE_NAME", text)
                    self.assertNotIn("fake-value", text)
                    if where != "stderr":
                        self.assertIn(self.id(), text)

    def test_a_call_is_one_log_entry(self):
        self.assertEqual(len(self.call(["--user", "a\nb"])["log"].splitlines()), 1)

    def test_a_helper_that_cannot_start_still_records_the_tool(self):
        with mock.patch.object(sys, "executable", os.path.join(self.tmp, "no-python")):
            shown = self.call(["--setenv=FAKE_NAME=fake-value"])
        for where, text in shown.items():
            with self.subTest(where=where):
                self.assertIn("systemd-run", text)
                self.assertNotIn("fake-value", text)
        self.assertIn(self.id(), shown["log"])

    def test_a_blocked_git_call_shows_the_name_and_never_the_value(self):
        argv = ["fetch", "https://example.com/acme/lib.git", "--setenv=FAKE_NAME=fake-value"]
        proc = subprocess.run(
            [sys.executable, suiteguard.__file__, self.log, real_git(), *argv],
            cwd=self.tmp,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        for text in (proc.stderr, *suiteguard.read_offenders(self.log)):
            self.assertIn("git fetch https://example.com/acme/lib.git", text)
            self.assertIn("FAKE_NAME", text)
            self.assertNotIn("fake-value", text)
        self.assertEqual(len(suiteguard.read_offenders(self.log)), 1)


class LeakTest(unittest.TestCase):
    """A test that leaves a handle open fails under its own name."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-guard-"))
        self.path = os.path.join(self.tmp, "handle")

    def failures_of(self, body, buffer=False):
        """The `(test id, message)` failures of one inner test running `body`."""

        class Inner(unittest.TestCase):
            def test_inner(self):
                body(self)

        result = unittest.TestResult()
        result.buffer = buffer
        Inner("test_inner").run(result)
        self.assertEqual(result.errors, [])
        return [(case.id(), text) for case, text in result.failures]

    def assert_leak(self, body, what, buffer=False):
        failures = self.failures_of(body, buffer)
        self.assertEqual(len(failures), 1)
        name, text = failures[0]
        self.assertTrue(name.endswith("Inner.test_inner"), name)
        self.assertIn(what, text)

    def test_a_dropped_file_fails_the_test(self):
        def body(case):
            open(self.path, "w", encoding="utf-8")

        self.assert_leak(body, "unclosed file")

    def test_a_file_kept_on_the_case_fails_the_test(self):
        def body(case):
            case.handle = open(self.path, "w", encoding="utf-8")

        self.assert_leak(body, "unclosed file")

    def test_a_file_in_a_cycle_fails_the_test(self):
        def body(case):
            ring = [open(self.path, "w", encoding="utf-8")]
            ring.append(ring)

        self.assert_leak(body, "unclosed file")

    def test_a_leak_under_buffered_output_fails_the_test(self):
        def body(case):
            open(self.path, "w", encoding="utf-8")

        self.assert_leak(body, "unclosed file", buffer=True)

    def test_a_leak_counts_when_the_runner_ignores_warnings(self):
        def body(case):
            open(self.path, "w", encoding="utf-8")

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.assert_leak(body, "unclosed file")

    def test_other_warnings_still_reach_the_runner(self):
        def body(case):
            warnings.warn("not a leak", UserWarning, stacklevel=1)

        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always")
            self.assertEqual(self.failures_of(body), [])
        self.assertEqual([str(entry.message) for entry in seen], ["not a leak"])

    @unittest.skipIf(sys.version_info < (3, 14), "tempfile does not warn on 3.13 and older")
    def test_a_dropped_temp_file_fails_the_test(self):
        def body(case):
            tempfile.NamedTemporaryFile(dir=self.tmp)

        self.assert_leak(body, "_TemporaryFileWrapper")

    @unittest.skipIf(sys.version_info < (3, 13), "sqlite3 warns from Python 3.13")
    def test_an_open_database_fails_the_test(self):
        def body(case):
            case.conn = sqlite3.connect(self.path)

        self.assert_leak(body, "unclosed database")

    @unittest.skipIf(sys.version_info < (3, 13), "sqlite3 warns from Python 3.13")
    def test_an_open_in_memory_database_fails_its_own_test(self):
        def opens_a_descriptor(case):
            # Left open on purpose: a new descriptor makes the guard collect.
            fd = os.open(os.devnull, os.O_RDONLY)
            self.addCleanup(os.close, fd)

        for name, uri in (
            (":memory:", False),
            (b":memory:", False),
            ("", False),
            ("file::memory:", True),
            ("file:shared?mode=memory&cache=shared", True),
        ):
            with self.subTest(name=name):

                def leaks(case, name=name, uri=uri):
                    conn = sqlite3.connect(name, uri=uri)
                    conn.execute("select 1")

                self.assert_leak(leaks, "unclosed database")
                self.assertEqual(self.failures_of(opens_a_descriptor), [])

    def test_a_closed_in_memory_database_passes(self):
        def body(case):
            case.conn = sqlite3.connect(":memory:")
            case.addCleanup(case.conn.close)

        self.assertEqual(self.failures_of(body), [])

    def test_closed_handles_pass(self):
        def body(case):
            case.conn = sqlite3.connect(self.path)
            case.addCleanup(case.conn.close)
            with open(self.path + ".txt", "w", encoding="utf-8") as case.handle:
                pass

        self.assertEqual(self.failures_of(body), [])
