"""The takeoff ritual (`scripts/pre_pr_check.py`) on scratch repos."""

import importlib.util
import io
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from korapy import checkstamp

from .test_gitrun import NOT_NEWLINES
from .test_hooks import clean_env

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pre_pr_check.py"
_spec = importlib.util.spec_from_file_location("pre_pr_check", SCRIPT)
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

GOOD_BODY = "Closes #7\n\nWhat and why.\n\n## Review\n\nReviewer: reviewer-7. No findings.\n"


class Body(unittest.TestCase):
    def test_a_good_body_passes(self):
        self.assertEqual(check.check_body(GOOD_BODY, "feat/7-thing"), [])

    def test_a_literal_newline_is_refused(self):
        found = check.check_body(GOOD_BODY + "a\\nb", "feat/7-thing")
        self.assertTrue(any("literal" in f for f in found))

    def test_a_literal_newline_inside_code_passes(self):
        self.assertEqual(check.check_body(GOOD_BODY + '`--body "a\\nb"`', "feat/7-thing"), [])

    def test_the_branch_ticket_must_be_linked(self):
        found = check.check_body(GOOD_BODY.replace("#7", "#8"), "feat/7-thing")
        self.assertTrue(any("does not link #7" in f for f in found))

    def test_refs_counts_as_a_link(self):
        self.assertEqual(check.check_body(GOOD_BODY.replace("Closes", "Refs"), "feat/7-thing"), [])

    def test_an_empty_review_section_is_refused(self):
        found = check.check_body("Closes #7\n\n## Review\n\n", "feat/7-thing")
        self.assertTrue(any("## Review" in f for f in found))

    def test_a_missing_review_section_is_refused(self):
        found = check.check_body("Closes #7\n", "feat/7-thing")
        self.assertTrue(any("## Review" in f for f in found))


class Template(unittest.TestCase):
    def test_the_rendered_template_passes_the_body_check(self):
        path = Path(__file__).resolve().parent.parent / ".github" / "pull_request_template.md"
        body = path.read_text(encoding="utf-8").replace("#N", "#81")
        self.assertEqual(check.check_body(body, "docs/81-release-readiness"), [])


class TicketWorktree(unittest.TestCase):
    """A main clone with origin/master and a ticket worktree under .worktrees/.

    Helpers only, no tests of its own, so the suite runs each gate once.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = clean_env()
        self.patch_env()
        root = Path(tmp.name)
        self.remote, self.main = root / "remote.git", root / "main"
        self.run_git(root, "init", "-q", "--bare", str(self.remote))
        self.run_git(root, "init", "-q", "-b", "master", str(self.main))
        self.commit(self.main, "chore: base")
        self.run_git(self.main, "remote", "add", "origin", str(self.remote))
        self.run_git(self.main, "push", "-q", "origin", "master")
        self.tree = self.main / ".worktrees" / "7-thing"
        self.run_git(
            self.main,
            "worktree",
            "add",
            "-q",
            "-b",
            "feat/7-thing",
            str(self.tree),
            "origin/master",
        )
        self.body = root / "body.md"
        self.body.write_text(GOOD_BODY)

    def patch_env(self):
        saved = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)

    def run_git(self, cwd, *args):
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def commit(self, cwd, message, name="f", text=None):
        (Path(cwd) / name).write_text(text or message)
        self.run_git(cwd, "add", name)
        self.run_git(cwd, "commit", "-q", "--no-verify", "-m", message)

    def takeoff(self, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check.main(["--body", str(self.body), "--cwd", str(cwd or self.tree)])
        return code, err.getvalue()


class Tree(TicketWorktree):
    """The takeoff gates on a ticket worktree (no --test)."""

    def test_a_clean_ticket_worktree_passes(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.assertEqual(self.takeoff(), (0, ""))

    def test_the_main_clone_is_refused(self):
        self.run_git(self.main, "checkout", "-q", "-b", "feat/8-other")
        code, err = self.takeoff(self.main)
        self.assertEqual(code, 1)
        self.assertIn("not a worktree under .worktrees/", err)

    def test_a_dirty_tree_is_refused(self):
        (self.tree / "loose").write_text("x")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("uncommitted changes", err)

    def test_a_tree_behind_master_is_refused(self):
        self.commit(self.main, "chore: moves on", name="h")
        self.run_git(self.main, "push", "-q", "origin", "master")
        self.run_git(self.tree, "fetch", "-q", "origin")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("behind origin/master", err)

    def test_a_bad_commit_subject_is_refused(self):
        self.commit(self.tree, "added a thing", name="g")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("subject must be", err)

    def test_an_em_dash_in_an_added_line_is_refused(self):
        self.commit(self.tree, "docs: add a line", name="g", text="one — two\n")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("g:1: em-dash", err)

    def test_an_em_dash_after_any_line_separator_is_refused(self):
        for number, char in enumerate(NOT_NEWLINES):
            text = f"one{char}\u2014 two\n"
            self.commit(self.tree, "docs: add a line", name=f"g{number}", text=text)
        _, err = self.takeoff()
        self.assertEqual(err.count("branch diff: "), len(NOT_NEWLINES), err)

    def test_an_em_dash_on_a_line_that_starts_with_plus_plus_is_refused(self):
        self.commit(self.tree, "docs: add a line", name="g h", text="one\n++ \u2014 two\n")
        for color in ("auto", "always"):
            self.run_git(self.tree, "config", "color.ui", color)
            with self.subTest(color=color):
                code, err = self.takeoff()
                self.assertEqual(code, 1)
                self.assertIn(": g h:2: em-dash", err)

    def test_a_textconv_driver_hides_no_em_dash(self):
        self.run_git(self.tree, "config", "diff.conv.textconv", "true")
        self.commit(self.tree, "docs: mark it", name=".gitattributes", text="*.md diff=conv\n")
        self.commit(self.tree, "docs: add a line", name="g.md", text="one \u2014 two\n")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn(": g.md:1: em-dash", err)

    def test_an_em_dash_counts_in_binary_looking_text_not_in_a_blob(self):
        (self.tree / "a.png").write_bytes(b"\x89PNG\x00\xff\n" + "\u2014\n".encode())
        self.run_git(self.tree, "add", "a.png")
        self.commit(self.tree, "docs: mark it", name=".gitattributes", text="*.md -diff\n")
        self.assertEqual(self.takeoff(), (0, ""))
        self.commit(self.tree, "docs: add a line", name="g.md", text="one \u2014 two\n")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn(": g.md:1: em-dash", err)

    def test_a_line_a_later_commit_removes_is_refused(self):
        lines = {
            "conflict-marker": "<" * 7 + " ours\n",
            "personal-data": "write to jane@" + "private.example\n",
        }
        for text in lines.values():
            self.commit(self.tree, "docs: add a line", name="g.md", text=text)
        self.commit(self.tree, "docs: remove it", name="g.md", text="clean\n")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        for rule in lines:
            self.assertRegex(err, rf"pre-pr-check: commit \w+: g\.md:1: {rule}")
        self.assertNotIn("branch diff", err)
        self.assertIn(
            "a later commit does not remove the line or path from the branch history", err
        )
        self.assertIn("already pushed, tell the maintainer", err)
        self.assertNotIn("remove it in a new commit", err)

    def test_a_path_a_later_commit_removes_is_refused(self):
        name = "jane@" + "private.example"
        self.commit(self.tree, "docs: add a file", name=name)
        self.run_git(self.tree, "mv", name, "g.md")
        self.run_git(self.tree, "commit", "-q", "-m", "docs: rename it")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertRegex(err, rf"pre-pr-check: commit \w+: path {name}: personal-data: email")
        self.assertNotIn("branch diff", err)

    def test_a_line_a_merge_brings_back_is_refused(self):
        self.commit(
            self.main, "docs: slip", name="g.md", text="write to jane@" + "private.example\n"
        )
        self.run_git(self.main, "push", "-q", "origin", "master")
        self.run_git(self.tree, "merge", "-q", "--ff-only", "origin/master")
        self.commit(self.tree, "docs: topic", name="h.md")
        self.commit(self.main, "docs: fix it", name="g.md", text="clean\n")
        self.run_git(self.main, "push", "-q", "origin", "master")
        self.run_git(self.tree, "merge", "-q", "--no-commit", "--no-ff", "origin/master")
        self.run_git(self.tree, "checkout", "-q", "HEAD", "--", "g.md")
        self.run_git(self.tree, "commit", "-q", "-m", "Merge branch 'master'")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("branch diff: g.md:1: personal-data", err)
        self.assertNotIn("pre-pr-check: commit ", err)
        self.assertIn("remove it in a new commit", err)
        self.assertNotIn("a later commit does not remove", err)
        self.commit(self.tree, "docs: remove it", name="g.md", text="clean\n")
        self.assertEqual(self.takeoff(), (0, ""))

    def test_a_tag_named_like_the_base_hides_no_commit(self):
        self.commit(self.tree, "docs: add a line", name="g.md", text="one \u2014 two\n")
        self.run_git(self.tree, "tag", "origin/master")
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertRegex(err, r"commit \w+: g\.md:1: em-dash")

    def test_the_output_encoding_garbles_no_message(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        for encoding in ("UTF-16", "IBM037"):
            self.run_git(self.tree, "config", "i18n.logOutputEncoding", encoding)
            with self.subTest(encoding=encoding):
                self.assertEqual(self.takeoff(), (0, ""))

    def test_a_replace_ref_hides_no_commit_the_branch_is_behind(self):
        self.commit(self.main, "docs: newer")
        self.run_git(self.main, "push", "-q", "origin", "master")
        self.commit(self.tree, "docs: topic", name="g")
        merged = self.run_git(
            self.tree, "commit-tree", "-p", "origin/master", "-m", "x", "HEAD^{tree}"
        )
        self.run_git(self.tree, "replace", "HEAD", merged.stdout.strip())
        code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn("behind origin/master", err)

    def test_a_diff_from_git_is_read_at_the_seam(self):
        real = check.gitrun.run

        def fake(args, cwd=None, **kwargs):
            if "--name-status" in args:
                return subprocess.CompletedProcess(args, 0, "", "")
            if "diff" in args:
                diff = "+++ b/g\n@@ -0,0 +3 @@\n+++ \u2014\n"
                return subprocess.CompletedProcess(args, 0, diff, "")
            return real(args, cwd, **kwargs)

        self.commit(self.tree, "feat(x): add the thing", name="g")
        with mock.patch.object(check.gitrun, "run", fake):
            code, err = self.takeoff()
        self.assertEqual(code, 1)
        self.assertIn(": g:3: em-dash", err)

    def test_a_failed_git_read_is_exit_4_not_clean(self):
        real = check.gitrun.run
        self.commit(self.tree, "feat(x): add the thing", name="g")
        for read in ("log", "rev-list", "diff", "--name-status"):

            def broken(args, cwd=None, *, failing=read, **kwargs):
                if failing in args:
                    return subprocess.CompletedProcess(args, 128, "", "fatal: broken\nhint: x\n")
                return real(args, cwd, **kwargs)

            with self.subTest(read=read), mock.patch.object(check.gitrun, "run", broken):
                code, err = self.takeoff()
                self.assertEqual(code, 4, err)
                self.assertEqual(len(err.splitlines()), 1, err)
                self.assertIn("fatal: broken hint: x", err)

    def test_a_failed_git_read_is_listed_beside_a_tree_problem(self):
        (self.tree / "loose").write_text("x")
        failure = check.gitrun.GitError("cannot diff: fatal: broken")
        with mock.patch.object(check, "check_commits", side_effect=failure):
            code, err = self.takeoff()
        self.assertEqual(code, 1, err)
        self.assertIn("uncommitted changes", err)
        self.assertIn("pre-pr-check: cannot diff: fatal: broken\n", err)

    def test_an_unresolved_base_still_names_its_fix(self):
        with mock.patch.multiple(check, BASE="origin/none", BASE_NAME="origin/none"):
            code, err = self.takeoff()
        self.assertEqual(code, 1, err)
        self.assertIn("origin/none does not resolve: git fetch origin", err)

    def test_a_missing_body_is_a_usage_error(self):
        self.body.unlink()
        self.assertEqual(self.takeoff()[0], 4)


class StampReuse(TicketWorktree):
    """--test reuses a fresh matrix stamp instead of running the suite again."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)
        cache_patch = mock.patch.dict(os.environ, {"KORAPY_CACHE": str(self.cache)})
        cache_patch.start()
        self.addCleanup(cache_patch.stop)
        self.suite_calls = []
        suite_patch = mock.patch.object(check, "run_suite", self.fake_suite)
        suite_patch.start()
        self.addCleanup(suite_patch.stop)

    def fake_suite(self, cwd):
        self.suite_calls.append(str(cwd))
        return self.suite_result

    suite_result = 0

    def tree_hash(self):
        return self.run_git(self.tree, "rev-parse", "HEAD^{tree}").stdout.strip()

    def write_stamp(self, tree=None, pythons="3.11 3.14", now=None):
        resolved = tree or self.tree_hash()
        text = checkstamp.format_stamp(resolved, pythons, now if now is not None else time.time())
        path = Path(checkstamp.stamp_path(resolved))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def takeoff_test(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check.main(
                [
                    "--body",
                    str(self.body),
                    "--cwd",
                    str(self.tree),
                    "--test",
                    "--pythons",
                    "3.11 3.14",
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def test_a_fresh_stamp_skips_the_suite(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.write_stamp()
        code, out, err = self.takeoff_test()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.suite_calls, [])
        self.assertIn("reusing the green proof", out)

    def test_a_missing_stamp_runs_the_suite(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        code, out, err = self.takeoff_test()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.suite_calls, [str(self.tree)])

    def test_a_stale_stamp_runs_the_suite(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.write_stamp(now=time.time() - checkstamp.STAMP_MAX_AGE_S - 1)
        self.takeoff_test()
        self.assertEqual(self.suite_calls, [str(self.tree)])

    def test_a_stamp_for_another_tree_runs_the_suite(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.write_stamp()
        self.commit(self.tree, "feat(x): add more", name="h")
        self.takeoff_test()
        self.assertEqual(self.suite_calls, [str(self.tree)])

    def test_a_stamp_for_other_interpreters_runs_the_suite(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.write_stamp(pythons="3.11")
        self.takeoff_test()
        self.assertEqual(self.suite_calls, [str(self.tree)])

    def test_a_failing_suite_still_fails(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.suite_result = 1
        code, out, err = self.takeoff_test()
        self.assertEqual(code, 1)
        self.assertIn("the test suite failed", err)

    def test_a_busy_lane_reports_retry_with_exit_75(self):
        self.commit(self.tree, "feat(x): add the thing", name="g")
        self.suite_result = 75
        code, out, err = self.takeoff_test()
        self.assertEqual(code, 75)
        self.assertIn("lane busy", err)
        self.assertNotIn("the test suite failed", err)


class LaneWrap(unittest.TestCase):
    """The takeoff ritual queues on the test lane only on the lane switch."""

    def run_argv(self, env):
        seen = {}

        def fake_run(argv, cwd=None, **kwargs):
            seen.setdefault("argv", argv)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(check.subprocess, "run", fake_run):
            self.assertEqual(check.run_suite("/tmp/work", env=env), 0)
        return seen["argv"]

    def test_a_switched_run_runs_inside_a_lane_slot(self):
        for env in ({"KORAPY_LANE": "1"}, {"LANE": "1"}):
            with self.subTest(env=env):
                self.assertEqual(
                    self.run_argv(env),
                    [
                        "uv",
                        "run",
                        "--locked",
                        *check.LANE_ARGV,
                        "uv",
                        "run",
                        "--locked",
                        *check.SUITE_ARGV,
                    ],
                )

    def test_a_persons_run_skips_the_lane(self):
        self.assertEqual(
            self.run_argv({}),
            ["uv", "run", "--locked", *check.SUITE_ARGV],
        )

    def test_lane_zero_forces_no_lane(self):
        self.assertEqual(
            self.run_argv({"LANE": "0", "KORAPY_LANE": "1"}),
            ["uv", "run", "--locked", *check.SUITE_ARGV],
        )

    def test_the_agent_marker_alone_skips_the_lane(self):
        self.assertEqual(
            self.run_argv({"KORAPY_AGENT": "1"}),
            ["uv", "run", "--locked", *check.SUITE_ARGV],
        )

    def test_the_lane_wrap_matches_the_makefile(self):
        import re

        makefile = Path(__file__).resolve().parent.parent / "Makefile"
        definition = next(
            line
            for line in makefile.read_text(encoding="utf-8").splitlines()
            if line.startswith("LANE_TESTS = ")
        )
        self.assertIn("KORAPY_LANE", definition)
        self.assertNotIn("KORAPY_AGENT", definition)
        wraps = re.findall(r"korapy lane run --name tests --", definition)
        self.assertEqual(len(wraps), 2)
        for wrap in wraps:
            self.assertEqual(wrap.split(), list(check.LANE_ARGV))

    def test_a_matrix_stamp_covers_a_pinned_takeoff(self):
        text = checkstamp.format_stamp("9" * 40, ["3.11", "3.14"], time.time())
        reused, _ = check.suite_proof_with(text, "9" * 40, ["3.14"], time.time())
        self.assertTrue(reused)

    def test_one_proof_skips_both_the_takeoff_and_the_gate(self):
        from korapy import push

        text = checkstamp.format_stamp("9" * 40, ["3.14"], time.time())
        reused, _ = check.suite_proof_with(text, "9" * 40, ["3.14"], time.time())
        self.assertTrue(reused)
        skip, reason = push.proof_decision(text, tree="9" * 40, now=time.time(), dirty=False)
        self.assertEqual((skip, reason), (True, "proof"))


class RerunOnce(unittest.TestCase):
    """A failed ship gate reruns only the failed tests once, then records.

    The first run fails on timing under host load; the rerun of just
    the failed ids passes and the ship goes on. A rerun that still
    fails records the give-up with the failed tests and the log path.
    """

    FAILED_OUT = (
        "FAIL: test_y_inside_tmux_with_clipboard_off_says_unverified "
        "(tests.test_tui_smoke.TuiSmoke)\n"
        "FAILED (failures=1)\n"
    )
    FAILED_ID = (
        "tests.test_tui_smoke.TuiSmoke.test_y_inside_tmux_with_clipboard_off_says_unverified"
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state = root / "state"
        self.cache = root / "cache"
        self.state.mkdir()
        self.cache.mkdir()
        self.env = {"KORAPY_STATE": str(self.state), "KORAPY_CACHE": str(self.cache)}
        enabled = mock.patch.object(check.shipgate, "rerun_enabled", return_value=True)
        enabled.start()
        self.addCleanup(enabled.stop)

    def run_suite(self, scripts, env=None):
        """Run `run_suite` with faked subprocess calls, returning calls/output."""
        calls = []
        use_env = dict(self.env)
        use_env.update(env or {})

        def fake_run(argv, **kwargs):
            calls.append(list(argv))
            if argv and argv[0] == "git":
                return subprocess.CompletedProcess(
                    argv, 0, "fix/2330-the-ship-gate-fails-tmux-smoke-tests\n", ""
                )
            return scripts.pop(0)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check.subprocess, "run", fake_run):
            with redirect_stdout(out), redirect_stderr(err):
                code = check.run_suite("/tmp/work", env=use_env)
        return code, calls, out.getvalue(), err.getvalue()

    def test_a_loaded_host_failure_passes_on_rerun(self):
        code, calls, out, err = self.run_suite(
            [
                subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
                subprocess.CompletedProcess([], 0, "OK\n", ""),
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            calls[1], ["uv", "run", "--locked", *check.shipgate.RERUN_ARGV, self.FAILED_ID]
        )
        self.assertEqual(calls[2][0], "git")
        self.assertIn("rerunning 1 failed test", out)
        self.assertIn("passed on rerun", out)

    def test_a_loaded_host_failure_replays_every_failed_id(self):
        both = (
            "FAIL: test_b (tests.test_m.C)\nERROR: test_c (tests.test_m.C)\nFAILED (failures=2)\n"
        )
        code, calls, out, err = self.run_suite(
            [
                subprocess.CompletedProcess([], 1, both, ""),
                subprocess.CompletedProcess([], 1, both, ""),
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            calls[1],
            [
                "uv",
                "run",
                "--locked",
                *check.shipgate.RERUN_ARGV,
                "tests.test_m.C.test_b",
                "tests.test_m.C.test_c",
            ],
        )
        records = check.shipgate.load(env=self.env)
        (entry,) = records.values()
        self.assertEqual(entry["failed_tests"], ["tests.test_m.C.test_b", "tests.test_m.C.test_c"])
        self.assertIn("rerunning 2 failed test", out)

    def test_an_unreadable_branch_records_nothing(self):
        git_out = []
        scripts = [
            subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
            subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
        ]

        def fake_run(argv, **kwargs):
            if argv and argv[0] == "git":
                git_out.append(list(argv))
                return subprocess.CompletedProcess(argv, 1, "", "no branch")
            return scripts.pop(0)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(check.subprocess, "run", fake_run):
            with redirect_stdout(out), redirect_stderr(err):
                code = check.run_suite("/tmp/work", env=self.env)
        self.assertEqual(code, 1)
        self.assertIn("gave up", out.getvalue() + err.getvalue())
        self.assertEqual(list(self.cache.rglob("*.log")), [])
        self.assertEqual(check.shipgate.load(env=self.env), {})

    def test_a_lane_rerun_keeps_its_slot(self):
        code, calls, out, err = self.run_suite(
            [
                subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
                subprocess.CompletedProcess([], 0, "OK\n", ""),
            ],
            env={"KORAPY_LANE": "1"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            calls[1],
            [
                "uv",
                "run",
                "--locked",
                *check.LANE_ARGV,
                "uv",
                "run",
                "--locked",
                *check.shipgate.RERUN_ARGV,
                self.FAILED_ID,
            ],
        )

    def test_a_rerun_failure_records_the_give_up(self):
        code, calls, out, err = self.run_suite(
            [
                subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
                subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 3)
        self.assertIn("gave up", out + err)
        self.assertIn(self.FAILED_ID, out + err)
        saved = list(self.cache.rglob("*.log"))
        self.assertEqual(len(saved), 1)
        self.assertIn("FAIL: test_y_inside_tmux", saved[0].read_text(encoding="utf-8"))
        records = check.shipgate.load(env=self.env)
        self.assertEqual(list(records), ["fix/2330-the-ship-gate-fails-tmux-smoke-tests"])
        entry = records["fix/2330-the-ship-gate-fails-tmux-smoke-tests"]
        self.assertEqual(entry["ticket"], 2330)
        self.assertEqual(entry["failed_tests"], [self.FAILED_ID])
        self.assertEqual(entry["log"], str(saved[0]))

    def test_unparseable_failures_run_once(self):
        code, calls, out, err = self.run_suite([subprocess.CompletedProcess([], 1, "boom\n", "")])
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("rerunning", out)

    def test_a_disabled_rerun_runs_once(self):
        with mock.patch.object(check.shipgate, "rerun_enabled", return_value=False):
            code, calls, out, err = self.run_suite(
                [subprocess.CompletedProcess([], 1, self.FAILED_OUT, "")]
            )
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)

    def test_a_busy_lane_never_reruns(self):
        code, calls, out, err = self.run_suite([subprocess.CompletedProcess([], 75, "", "")])
        self.assertEqual(code, 75)
        self.assertEqual(len(calls), 1)

    def test_a_busy_lane_on_rerun_counts_no_give_up(self):
        code, calls, out, err = self.run_suite(
            [
                subprocess.CompletedProcess([], 1, self.FAILED_OUT, ""),
                subprocess.CompletedProcess([], 75, "", ""),
            ]
        )
        self.assertEqual(code, 75)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("gave up", out + err)
        self.assertEqual(list(self.cache.rglob("*.log")), [])
        self.assertEqual(check.shipgate.load(env=self.env), {})


if __name__ == "__main__":
    unittest.main()
