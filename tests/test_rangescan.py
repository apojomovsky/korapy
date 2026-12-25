"""The whole-range line scan: every commit, merges included, fail closed."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from korapy import gitrun, rangescan, staged
from tests.test_gitrun import graft
from tests.test_hooks import clean_env

DASH = "one \u2014 two\n"
MARKER = "<" * 7 + " ours\n"
EMAIL = "write to jane@" + "private.example\n"
NAME = "jane@" + "private.example"
ZERO = "0" * 40


class ScanRepo(unittest.TestCase):
    """A scratch repository with no hook, so any line can be committed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.env = clean_env()
        subprocess.run(
            ["git", "init", "-q", "-b", "master", str(self.repo)], check=True, env=self.env
        )
        self.base = self.commit("a.md", "base\n")

    def git(self, *args):
        proc = subprocess.run(
            ["git", *args], cwd=self.repo, capture_output=True, text=True, env=self.env
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def commit(self, name, text):
        data = text if isinstance(text, bytes) else text.encode()
        (self.repo / name).write_bytes(data)
        self.git("add", name)
        self.git("commit", "-q", "-m", "chore: x")
        return self.git("rev-parse", "HEAD")

    def scan(self, *bases, tips=("HEAD",)):
        return rangescan.scan(tips, bases or (self.base,), str(self.repo), git=gitrun.run)


class Scan(ScanRepo):
    def test_a_clean_or_empty_range_has_no_finding(self):
        self.assertEqual(self.scan(), [])
        self.commit("a.md", "clean\n")
        self.assertEqual(self.scan(), [])

    def test_each_rule_of_the_staged_scan_applies(self):
        cases = {
            staged.RULE_EM_DASH: ("a.md", DASH),
            staged.RULE_CONFLICT: ("a.md", MARKER),
            staged.RULE_PERSONAL: ("a.md", EMAIL),
            staged.RULE_NOQA: ("a.py", "import os  # no" + "qa\n"),
        }
        for rule, (name, text) in cases.items():
            with self.subTest(rule=rule):
                before = self.git("rev-parse", "HEAD")
                sha = self.commit(name, text)
                (line,) = self.scan(before)
                self.assertTrue(line.startswith(f"commit {sha[:7]}: {name}:1: {rule}: "), line)

    def test_a_line_a_later_commit_removes_is_found(self):
        sha = self.commit("a.md", EMAIL)
        self.commit("a.md", "clean\n")
        (line,) = self.scan()
        self.assertIn(f"commit {sha[:7]}: a.md:1: personal-data", line)

    def test_a_commit_outside_the_range_is_not_scanned(self):
        old = self.commit("a.md", EMAIL)
        self.commit("b.md", "clean\n")
        self.assertEqual(self.scan(old), [])

    def test_a_root_commit_is_scanned(self):
        self.git("checkout", "-q", "--orphan", "fresh")
        self.commit("a.md", EMAIL)
        self.assertEqual(len(self.scan()), 1)

    def test_personal_data_in_a_binary_file_is_found(self):
        noise = b"\x89PNG\x00\xff\n" + DASH.encode()
        self.commit("a.png", noise)
        self.assertEqual(self.scan(), [])
        self.commit("a.png", noise + b"\xff\x00/" + b"home/someone/x\x00")
        (line,) = self.scan()
        self.assertIn("a.png:3: personal-data: home path", line)

    def test_several_tips_report_a_shared_commit_once(self):
        self.commit("a.md", EMAIL)
        self.git("branch", "other")
        self.assertEqual(len(self.scan(tips=("HEAD", "other"))), 1)


class Merges(ScanRepo):
    def sides(self, ours, theirs):
        """A branch `side` that holds `theirs`, and master with `ours`, both off base."""
        self.git("checkout", "-q", "-b", "side")
        self.commit(*theirs)
        self.git("checkout", "-q", "master")
        self.commit(*ours)

    def test_a_merged_in_commit_is_scanned_and_reported_once(self):
        self.sides(("b.md", "ours\n"), ("c.md", EMAIL))
        sha = self.git("rev-parse", "side")
        self.git("merge", "-q", "--no-edit", "side")
        (line,) = self.scan()
        self.assertIn(f"commit {sha[:7]}: c.md:1: ", line)

    def test_a_merge_of_the_base_does_not_report_the_lines_of_the_base(self):
        self.sides(("b.md", "ours\n"), ("c.md", EMAIL))
        self.git("merge", "-q", "--no-edit", "side")
        self.assertEqual(self.scan("side"), [])

    def test_a_line_only_the_merge_adds_is_found(self):
        self.sides(("b.md", "ours\n"), ("c.md", "theirs\n"))
        self.git("merge", "-q", "--no-commit", "--no-ff", "side")
        sha = self.commit("b.md", "ours\n" + MARKER)
        (line,) = self.scan("side")
        self.assertIn(f"commit {sha[:7]}: b.md:2: conflict-marker", line)

    def test_a_merge_does_not_report_a_line_of_its_first_parent_again(self):
        self.sides(("b.md", EMAIL), ("c.md", "theirs\n"))
        sha = self.git("rev-parse", "HEAD")
        self.git("merge", "-q", "--no-edit", "side")
        (line,) = self.scan()
        self.assertIn(f"commit {sha[:7]}: b.md:1: ", line)


class Paths(ScanRepo):
    """Personal data in a path needs no added line to be found."""

    def found(self, sha, path=NAME):
        return f"commit {sha[:7]}: path {path}: personal-data: email address {NAME!r}"

    def test_the_path_of_a_new_or_empty_or_binary_file_is_found(self):
        for text in ("clean\n", "", b"\x89PNG\x00\xff\n"):
            with self.subTest(text=text):
                self.git("reset", "-q", "--hard", self.base)
                sha = self.commit(NAME, text)
                self.assertEqual(self.scan(), [self.found(sha)])

    def test_the_target_of_a_rename_or_copy_is_found_and_the_source_is_not(self):
        self.git("config", "diff.renames", "copies")
        copy = self.commit(NAME, "base\n")
        self.assertEqual(self.scan(), [self.found(copy)])
        self.git("mv", NAME, "clean.md")
        self.git("commit", "-q", "-m", "chore: x")
        self.assertEqual(self.scan(copy), [])
        before = self.git("rev-parse", "HEAD")
        self.git("mv", "clean.md", NAME)
        self.git("commit", "-q", "-m", "chore: x")
        self.assertEqual(self.scan(before), [self.found(self.git("rev-parse", "HEAD"))])

    def test_a_change_in_place_or_a_delete_is_not_reported(self):
        old = self.commit(NAME, "clean\n")
        self.commit(NAME, "more\n")
        self.git("rm", "-q", NAME)
        self.git("commit", "-q", "-m", "chore: x")
        self.assertEqual(self.scan(old), [])

    def test_a_path_a_later_commit_removes_is_found(self):
        sha = self.commit(NAME, "clean\n")
        self.git("rm", "-q", NAME)
        self.git("commit", "-q", "-m", "chore: x")
        self.assertEqual(self.scan(), [self.found(sha)])

    def test_a_merge_is_charged_only_with_a_path_no_parent_has(self):
        self.git("checkout", "-q", "-b", "side")
        side = self.commit(NAME, "side\n")
        self.git("checkout", "-q", "master")
        self.commit("b.md", "ours\n")
        self.git("merge", "-q", "--no-commit", "--no-ff", "side")
        other = f"new-{NAME}"
        merge = self.commit(other, "merge\n")
        self.assertEqual(len(self.scan()), 2)
        (line,) = self.scan("side")
        self.assertTrue(line.startswith(f"commit {merge[:7]}: path {other}: "), line)
        self.assertIn(self.found(side), self.scan())

    def test_the_branch_diff_reports_the_paths_it_adds_since_the_merge_base(self):
        self.commit(NAME, "clean\n")
        self.git("checkout", "-q", "-b", "topic")
        self.commit("b.md", "topic\n")
        self.git("checkout", "-q", "master")
        self.git("rm", "-q", NAME)
        self.git("commit", "-q", "-m", "chore: x")

        def net():
            return rangescan.scan_net("topic", "master", str(self.repo), git=gitrun.run)

        self.assertEqual(net(), [])
        self.git("checkout", "-q", "topic")
        self.commit(f"new-{NAME}", "")
        (line,) = net()
        self.assertTrue(line.startswith(f"branch diff: path new-{NAME}: "), line)

    def test_a_replace_ref_hides_no_path(self):
        clean = self.commit("b.md", "clean\n")
        self.git("reset", "-q", "--hard", self.base)
        bad = self.commit(NAME, "")
        self.git("replace", bad, clean)
        self.assertEqual(self.scan(), [self.found(bad)])


class OneReading(ScanRepo):
    """The hook reads a staged change with the git calls of the range gate."""

    def test_the_two_gates_differ_only_in_the_revisions(self):
        calls = []

        def git(args, cwd=None, **options):
            calls.append((args, options))
            return subprocess.CompletedProcess(args, 0, "", "")

        self.assertEqual(rangescan.pre_commit("some-index", git=git), 0)
        rangescan.scan_net("HEAD", "main", None, git=git)
        hook, gate = calls[:2], calls[2:]
        for (staged_args, options), (range_args, _) in zip(hook, gate, strict=True):
            self.assertEqual(options["env"]["GIT_INDEX_FILE"], "some-index")
            swapped = ["main...HEAD" if arg == "--cached" else arg for arg in staged_args]
            self.assertEqual(swapped, range_args)

    def test_an_unread_index_is_refused_on_one_line(self):
        for failing in ("-U0", "--name-status"):

            def broken(args, cwd=None, *, failing=failing, **options):
                code = 128 if failing in args else 0
                return subprocess.CompletedProcess(args, code, "", "fatal: broken\n")

            err = io.StringIO()
            with self.subTest(failing=failing), redirect_stderr(err):
                self.assertEqual(rangescan.pre_commit("some-index", git=broken), 1)
                self.assertEqual(len(err.getvalue().splitlines()), 1)
                self.assertIn("fatal: broken", err.getvalue())


class Net(ScanRepo):
    def test_a_line_a_merge_keeps_after_the_base_removed_it_is_found(self):
        self.commit("a.md", EMAIL)
        self.git("checkout", "-q", "-b", "topic")
        self.commit("b.md", "topic\n")
        self.git("checkout", "-q", "master")
        fixed = self.commit("a.md", "clean\n")
        self.git("checkout", "-q", "topic")
        self.git("merge", "-q", "--no-commit", "--no-ff", "master")
        self.commit("a.md", EMAIL)
        self.assertEqual(self.scan(fixed), [])
        (line,) = rangescan.scan_net("HEAD", fixed, str(self.repo), git=gitrun.run)
        self.assertIn("branch diff: a.md:1: personal-data", line)

    def test_a_line_the_base_removed_later_is_not_charged_to_a_branch_behind(self):
        self.commit("a.md", EMAIL)
        self.git("checkout", "-q", "-b", "topic")
        self.commit("b.md", "topic\n")
        self.git("checkout", "-q", "master")
        self.commit("a.md", "clean\n")
        net = rangescan.scan_net("topic", "master", str(self.repo), git=gitrun.run)
        self.assertEqual(net, [])


class Replaced(ScanRepo):
    def test_a_replace_ref_hides_no_line(self):
        clean = self.commit("a.md", "clean\n")
        self.git("reset", "-q", "--hard", self.base)
        bad = self.commit("a.md", EMAIL)
        self.git("replace", bad, clean)
        self.assertEqual(len(self.scan()), 1)
        net = rangescan.scan_net("HEAD", self.base, str(self.repo), git=gitrun.run)
        self.assertEqual(len(net), 1)


class Grafted(ScanRepo):
    def test_a_graft_on_the_base_hides_no_line(self):
        graft(str(self.repo), self.base, self.commit("a.md", EMAIL))
        self.assertEqual(len(self.scan()), 1)
        net = rangescan.scan_net("HEAD", self.base, str(self.repo), git=gitrun.run)
        self.assertEqual(len(net), 1)


class FailClosed(ScanRepo):
    def test_a_range_git_cannot_read_raises(self):
        self.commit("a.md", "clean\n")
        for tips, bases in ((("nope",), ()), (("HEAD",), ("1" * 40,)), (("HEAD^{tree}",), ())):
            with self.subTest(tips=tips, bases=bases), self.assertRaises(gitrun.GitError):
                rangescan.scan(tips, bases, str(self.repo), git=gitrun.run)

    def test_any_failing_read_raises(self):
        self.commit("a.md", "clean\n")
        for failing in ("rev-list", "diff", "--name-status"):

            def broken(args, cwd=None, *, failing=failing):
                if failing in args:
                    return subprocess.CompletedProcess(args, 128, "", "fatal: broken\n")
                return gitrun.run(args, cwd)

            with self.subTest(failing=failing), self.assertRaises(gitrun.GitError):
                rangescan.scan(["HEAD"], [self.base], str(self.repo), git=broken)

    def test_a_branch_diff_git_cannot_read_raises(self):
        with self.assertRaises(gitrun.GitError):
            rangescan.scan_net("HEAD", "nope", str(self.repo), git=gitrun.run)


class PrePushRefs(ScanRepo):
    def push(self, *rows):
        refs = self.repo.parent / "refs"
        refs.write_text("".join(f"{row}\n" for row in rows))
        err = io.StringIO()
        with redirect_stderr(err):
            code = rangescan.pre_push(str(refs), str(self.repo), git=gitrun.run)
        return code, err.getvalue()

    def test_a_new_branch_is_scanned_from_the_base_when_there_is_one(self):
        bad = self.commit("a.md", EMAIL)
        tip = self.commit("b.md", "clean\n")
        row = f"refs/heads/x {tip} refs/heads/x {ZERO}"
        code, err = self.push(row)
        self.assertEqual(code, 1)
        self.assertIn(f"pre-push: commit {bad[:7]}: a.md:1: personal-data", err)
        self.assertIn("whole history was scanned: run git fetch origin first", err)
        self.git("update-ref", rangescan.BASE, self.base)
        code, err = self.push(row)
        self.assertEqual(code, 1)
        self.assertNotIn("git fetch origin", err)
        self.assertIn("rewrite the unpushed commit", err)
        self.git("update-ref", rangescan.BASE, bad)
        self.assertEqual(self.push(row), (0, ""))

    def test_a_tag_named_like_the_base_hides_no_commit(self):
        self.git("update-ref", rangescan.BASE, self.base)
        bad = self.commit("a.md", EMAIL)
        self.git("tag", "origin/master", bad)
        self.assertEqual(self.push(f"refs/heads/x {bad} refs/heads/x {ZERO}")[0], 1)

    def test_a_graft_hides_no_commit(self):
        self.git("update-ref", rangescan.BASE, self.base)
        bad = self.commit("a.md", EMAIL)
        tip = self.commit("a.md", "clean\n")
        for commit, parent in ((tip, self.base), (self.base, tip)):
            graft(str(self.repo), commit, parent)
            for remote in (ZERO, self.base):
                with self.subTest(grafted=commit, remote=remote):
                    code, err = self.push(f"refs/heads/x {tip} refs/heads/x {remote}")
                    self.assertEqual(code, 1)
                    self.assertIn(f"pre-push: commit {bad[:7]}: a.md:1: personal-data", err)

    def test_an_existing_branch_is_scanned_from_its_remote_tip(self):
        bad = self.commit("a.md", EMAIL)
        tip = self.commit("b.md", "clean\n")
        self.assertEqual(self.push(f"refs/heads/x {tip} refs/heads/x {bad}"), (0, ""))
        self.assertEqual(self.push(f"refs/heads/x {tip} refs/heads/x {self.base}")[0], 1)

    def test_every_pushed_ref_is_scanned(self):
        bad = self.commit("a.md", EMAIL)
        rows = [
            f"refs/heads/{n} {oid} refs/heads/{n} {self.base}"
            for n, oid in (("x", self.base), ("y", bad))
        ]
        self.assertEqual(self.push(*rows)[0], 1)

    def test_a_delete_and_an_empty_push_have_nothing_to_scan(self):
        self.assertEqual(self.push(), (0, ""))
        self.assertEqual(self.push(f"(delete) {ZERO} refs/heads/x {self.base}"), (0, ""))

    def test_what_cannot_be_read_is_refused(self):
        rows = (
            "refs/heads/x",
            f"refs/heads/x {self.base} refs/heads/x {'1' * 40}",
        )
        for row in rows:
            with self.subTest(row=row):
                code, err = self.push(row)
                self.assertEqual(code, 1)
                self.assertEqual(len(err.splitlines()), 1, err)
        err = io.StringIO()
        with redirect_stderr(err):
            missing = os.path.join(str(self.repo), "none")
            self.assertEqual(rangescan.pre_push(missing, str(self.repo), git=gitrun.run), 1)


if __name__ == "__main__":
    unittest.main()
