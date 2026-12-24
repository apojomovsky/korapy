"""The commit-msg, pre-commit and pre-push hooks, run as git runs them."""

import os
import subprocess
import sys
import tempfile
import unittest
from importlib import resources
from pathlib import Path

from korapy import addedlines

HOOKS = Path(__file__).resolve().parent.parent / ".githooks"


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)


def clean_env(email="suite@korapy.invalid"):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="suite",
        GIT_AUTHOR_EMAIL=email,
        GIT_COMMITTER_NAME="suite",
        GIT_COMMITTER_EMAIL=email,
    )
    return env


class Repo(unittest.TestCase):
    hooks = ("commit-msg",)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = clean_env()
        self.repo = Path(self.tmp.name) / "repo"
        subprocess.run(
            ["git", "init", "-q", "-b", "master", str(self.repo)], check=True, env=self.env
        )
        hooks = Path(self.tmp.name) / "hooks"
        hooks.mkdir()
        for name in self.hooks:
            (hooks / name).symlink_to(HOOKS / name)
        git(self.repo, "config", "core.hooksPath", str(hooks), env=self.env)

    def commit(self, message, name="f", env=None):
        (self.repo / name).write_text(message)
        git(self.repo, "add", name, env=env or self.env)
        return git(self.repo, "commit", "-q", "-m", message, env=env or self.env)


class CommitMsg(Repo):
    def test_a_conventional_subject_passes(self):
        self.assertEqual(self.commit("chore(repo): add the skeleton").returncode, 0)

    def test_a_breaking_subject_without_scope_passes(self):
        self.assertEqual(self.commit("feat!: change the format").returncode, 0)

    def test_a_free_form_subject_is_refused(self):
        r = self.commit("added some files")
        self.assertEqual(r.returncode, 1)
        self.assertIn("subject must be", r.stderr)

    def test_a_trailer_is_refused(self):
        r = self.commit("chore: x\n\nCo-Authored-By: someone <a@b>")
        self.assertEqual(r.returncode, 1)
        self.assertIn("trailers", r.stderr)

    def test_an_em_dash_is_refused(self):
        r = self.commit("docs: one — two")
        self.assertEqual(r.returncode, 1)
        self.assertIn("em-dashes", r.stderr)

    def test_more_than_three_lines_is_refused(self):
        r = self.commit("chore: x\n\nline\nline")
        self.assertEqual(r.returncode, 1)
        self.assertIn("at most 3 lines", r.stderr)

    def test_a_fixture_identity_is_refused(self):
        r = self.commit("chore: x", env=clean_env("t@t"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("test-fixture value", r.stderr)

    def test_a_merge_subject_needs_a_merge_in_progress(self):
        self.assertEqual(self.commit("Merge branch 'x'").returncode, 1)

    def test_a_merge_subject_passes_during_a_merge(self):
        self.commit("chore: base")
        git(self.repo, "checkout", "-q", "-b", "side", env=self.env)
        self.commit("chore: side", name="g")
        git(self.repo, "checkout", "-q", "master", env=self.env)
        self.commit("chore: main", name="h")
        r = git(self.repo, "merge", "--no-ff", "-m", "Merge branch 'side'", "side", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)


class PreCommit(Repo):
    """The pre-commit hook gates format and staged lines, never the suite."""

    hooks = ("pre-commit",)

    def setUp(self):
        super().setUp()
        # The hook resolves korapy the way `uv run` does in the real
        # checkout; the scratch repo has no project, so put the real
        # sources on the path instead.
        src = Path(__file__).resolve().parent.parent / "src"
        self.env = dict(self.env, PYTHONPATH=str(src))

    def stage(self, name, text):
        (self.repo / name).write_text(text)
        git(self.repo, "add", name, env=self.env)

    def commit_staged(self, message="chore: x"):
        return git(self.repo, "commit", "-q", "-m", message, env=self.env)

    def test_a_clean_python_commit_passes(self):
        self.stage("a.py", "VALUE = 1\n")
        self.assertEqual(self.commit_staged().returncode, 0)

    def test_a_docs_only_commit_passes(self):
        self.stage("notes.md", "just words\n")
        self.assertEqual(self.commit_staged().returncode, 0)

    def test_an_unformatted_file_is_refused(self):
        self.stage("a.py", "VALUE   =   1\n")
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("format check", r.stderr)

    def test_a_staged_em_dash_is_refused(self):
        self.stage("a.py", "VALUE = 1\n" + "# " + "\u2014" + "\n")
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("em-dash", r.stderr)

    def test_a_staged_em_dash_after_a_carriage_return_is_refused(self):
        (self.repo / "notes.md").write_bytes("one\r\u2014 two\n".encode())
        git(self.repo, "add", "notes.md", env=self.env)
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("em-dash", r.stderr)

    def test_a_staged_em_dash_on_a_line_that_starts_with_plus_plus_is_refused(self):
        git(self.repo, "config", "diff.mnemonicPrefix", "true", env=self.env)
        self.stage("a b.md", "one\n++ " + "\u2014" + "\n")
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("pre-commit: a b.md:2: em-dash", r.stderr)

    def test_a_textconv_driver_hides_no_staged_em_dash(self):
        git(self.repo, "config", "diff.conv.textconv", "true", env=self.env)
        self.stage(".gitattributes", "*.md diff=conv\n")
        self.stage("a.md", "one " + "\u2014" + "\n")
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("pre-commit: a.md:1: em-dash", r.stderr)

    def test_the_hook_diffs_with_the_shared_options(self):
        hook = (HOOKS / "pre-commit").read_text()
        self.assertIn(f"git {' '.join(addedlines.DIFF_ARGV)} --cached -U0 ", hook)
        for option in ("--no-textconv", "--no-relative"):
            self.assertIn(option, addedlines.DIFF_ARGV)

    def test_a_staged_foreign_email_is_refused(self):
        content = 'CONTACT = "USER_AT_HOST"\n'.replace("USER_AT_HOST", "jane@" + "private.example")
        self.stage("a.py", content)
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("personal-data", r.stderr)


class PrePush(Repo):
    hooks = ("pre-push",)

    def setUp(self):
        super().setUp()
        # The hook runs the suite of the repo it is pushed from; this scratch
        # repo has a one-test suite that passes, so only the force guard
        # decides (an empty suite exits 5 on Python 3.12+). The suite is
        # tracked, like in a real checkout: untracked files count as a
        # dirty tree, which must run the suite. The shared proof lives in
        # a scratch cache dir, never the real one.
        self.cache = Path(self.tmp.name) / "cache"
        self.cache.mkdir(exist_ok=True)
        self.env = dict(self.env, KORAPY_CACHE=str(self.cache))
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / "tests" / "test_ok.py").write_text(
            "import unittest\n\nclass Ok(unittest.TestCase):\n"
            "    def test_ok(self):\n        pass\n"
        )
        git(self.repo, "add", "tests", env=self.env)
        # Byte-compiled suite output must not count as a dirty tree: real
        # checkouts ignore it, so the scratch repo does too.
        (self.repo / ".gitignore").write_text("__pycache__/\n")
        git(self.repo, "add", ".gitignore", env=self.env)
        self.remote = Path(self.tmp.name) / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True, env=self.env)
        git(self.repo, "remote", "add", "origin", str(self.remote), env=self.env)
        self.commit("chore: one")
        self.commit("chore: two", name="g")
        r = git(self.repo, "push", "-q", "origin", "master", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_fast_forward_push_passes(self):
        self.commit("chore: three", name="h")
        r = git(self.repo, "push", "-q", "origin", "master", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_force_push_is_refused(self):
        git(self.repo, "reset", "-q", "--hard", "HEAD~1", env=self.env)
        r = git(self.repo, "push", "-q", "--force", "origin", "master", env=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing a force push", r.stderr)

    def test_an_approved_force_push_passes(self):
        git(self.repo, "reset", "-q", "--hard", "HEAD~1", env=self.env)
        env = dict(self.env, KORAPY_FORCE_PUSH_APPROVED="1")
        r = git(self.repo, "push", "-q", "--force", "origin", "master", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_second_push_of_the_same_tree_reuses_the_proof(self):
        # The setUp push ran the full suite (the scratch plan helper is
        # unavailable without PYTHONPATH) and stamped the pinned proof, so
        # pushing the same tree again reuses it: a retry after a dropped
        # connection never pays for the suite twice.
        r = git(self.repo, "push", "origin", "master:copy", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reusing the green proof", r.stdout + r.stderr)
        self.assertNotIn("running the whole suite", r.stdout + r.stderr)

    def test_a_new_tree_runs_the_gate_again(self):
        self.commit("chore: three", name="h")
        r = git(self.repo, "push", "origin", "master", env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("reusing the green proof", r.stdout + r.stderr)

    def test_the_hook_reads_and_writes_the_shared_proof(self):
        text = (HOOKS / "pre-push").read_text()
        self.assertIn("push.hook_decision()", text)
        self.assertIn("push.record_pass()", text)
        self.assertNotIn("korapy-pre-push-stamp", text)

    def test_deleting_a_remote_branch_is_refused(self):
        r = git(self.repo, "push", "-q", "origin", ":master", env=self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing", r.stderr)


class SharedProof(PrePush):
    """The pre-push hook reuses the one shared proof for the same tree.

    The hook resolves the proof the way the takeoff does: the shared
    stamp under the cache dir, for the identical tree, covering the
    pinned interpreter, and a clean tree. Anything else runs the suite
    as before. Only a full-suite pass stamps; a skip writes nothing.
    """

    def setUp(self):
        super().setUp()
        import time

        from korapy import checkstamp

        self.checkstamp = checkstamp
        self.time = time
        src = Path(__file__).resolve().parent.parent / "src"
        self.proof_env = dict(self.env, PYTHONPATH=str(src))

    def write_stamp(self, tree=None, pythons="3.11 3.14", now=None):
        if tree is None:
            tree = git(self.repo, "rev-parse", "HEAD^{tree}", env=self.env).stdout.strip()
        text = self.checkstamp.format_stamp(tree, pythons, self.time.time() if now is None else now)
        (self.cache / f"{self.checkstamp.STAMP_NAME}-{tree}").write_text(text, encoding="utf-8")

    def push(self, *args):
        return git(self.repo, "push", *args, env=self.proof_env)

    def test_a_fresh_proof_for_a_new_tree_skips_the_suite(self):
        self.commit("chore: three", name="h")
        self.write_stamp()
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("green proof", r.stdout + r.stderr)

    def test_a_pinned_proof_skips_the_suite(self):
        self.commit("chore: three", name="h")
        self.write_stamp(pythons="3.14")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("green proof", r.stdout + r.stderr)

    def test_a_push_with_no_python_change_skips_tests_and_typecheck(self):
        self.commit("chore: three", name="h")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("skipping tests and the type check", r.stdout + r.stderr)

    def test_a_proof_skip_writes_no_git_stamp(self):
        self.commit("chore: three", name="h")
        self.write_stamp()
        self.assertEqual(self.push("origin", "master").returncode, 0)
        self.assertFalse((self.repo / ".git" / "korapy-pre-push-stamp").exists())

    def test_a_missing_proof_runs_the_suite(self):
        self.commit("chore: three", name="h")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_dirty_tree_with_a_fresh_proof_runs_the_suite(self):
        self.commit("chore: three", name="h")
        self.write_stamp()
        (self.repo / "loose").write_text("uncommitted")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_full_suite_pass_stamps_the_shared_proof(self):
        # A dirty tree runs the whole suite through the test lane; the pass
        # stamps the pinned proof, so the retry on the same clean tree
        # reuses it instead of running the suite again.
        self.commit("chore: three", name="h")
        (self.repo / "loose").write_text("uncommitted")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)
        (self.repo / "loose").unlink()
        r = self.push("origin", "master:copy")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("green proof", r.stdout + r.stderr)

    def test_a_dirty_tree_with_a_broken_suite_fails_the_push(self):
        # An untracked failing test keeps the tree hash but dirties the
        # working tree, so the hook must run the suite and the push must
        # fail, even with a fresh proof for the tree.
        self.write_stamp()
        (self.repo / "tests" / "test_broken_untracked.py").write_text(
            "import unittest\n\nclass Broken(unittest.TestCase):\n"
            "    def test_broken(self):\n        self.fail('untracked')\n"
        )
        r = self.push("origin", "master:copy")
        # The hook exits 2; git reports the refused push as 1.
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("test suite failed", r.stdout + r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_stale_proof_runs_the_suite(self):
        self.commit("chore: three", name="h")
        self.write_stamp(now=self.time.time() - self.checkstamp.STAMP_MAX_AGE_S - 1)
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_proof_for_another_tree_runs_the_suite(self):
        self.write_stamp()
        self.commit("chore: three", name="h")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_corrupt_proof_runs_the_suite(self):
        self.commit("chore: three", name="h")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}", env=self.env).stdout.strip()
        (self.cache / f"{self.checkstamp.STAMP_NAME}-{tree}").write_text(
            "not-a-stamp\n", encoding="utf-8"
        )
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)

    def test_a_subset_proof_runs_the_suite(self):
        self.commit("chore: three", name="h")
        self.write_stamp(pythons="3.11")
        r = self.push("origin", "master")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("green proof", r.stdout + r.stderr)


class SubsetPush(PrePush):
    """A push touching one module runs the type check plus its own tests.

    The pure `plan`/`report` units cover the decision; this covers the
    shell dispatch the hook adds around it: the `subset` word split, the
    `uv check` run, and the `unittest` run over the named modules.
    """

    def setUp(self):
        super().setUp()
        # The plan step resolves korapy the way `uv run` does in the real
        # checkout; the scratch repo has no project, so put the real
        # sources on the path instead. The proof step reads the takeoff
        # cache, which points at a scratch dir like everywhere else.
        src = Path(__file__).resolve().parent.parent / "src"
        cache = Path(self.tmp.name) / "cache"
        cache.mkdir(exist_ok=True)
        self.env = dict(self.env, PYTHONPATH=str(src), KORAPY_CACHE=str(cache))

    def push_change(self, test_body):
        target = self.repo / "tests" / "test_ok.py"
        target.write_text(
            "import unittest\n\n\nclass Ok(unittest.TestCase):\n"
            f"    def test_ok(self):\n        {test_body}\n"
        )
        git(self.repo, "add", "tests/test_ok.py", env=self.env)
        git(self.repo, "commit", "-q", "-m", "chore: three", env=self.env)
        return git(self.repo, "push", "origin", "master", env=self.env)

    def test_a_python_change_runs_the_type_check_and_its_tests(self):
        r = self.push_change("self.assertTrue(True)")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout + r.stderr
        self.assertIn("affected test module(s)", out)
        self.assertIn("tests.test_ok", out)
        self.assertNotIn("whole suite", out)

    def test_a_broken_test_module_fails_the_push(self):
        r = self.push_change("self.fail('broken')")
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertIn("affected tests failed", r.stdout + r.stderr)


class PackagedHooks(unittest.TestCase):
    """`korapy init` ships copies of the repo hooks: drift must fail loudly."""

    def test_commit_msg_matches_the_repo_hook_byte_for_byte(self):
        packaged = resources.files("korapy").joinpath("hooks/commit-msg").read_bytes()
        self.assertEqual(packaged, (HOOKS / "commit-msg").read_bytes())

    def test_pre_push_ships_the_guard_block_verbatim(self):
        repo_lines = (HOOKS / "pre-push").read_text().splitlines()
        end = next(i for i, line in enumerate(repo_lines) if line == "done")
        packaged = (
            resources.files("korapy").joinpath("hooks/pre-push").read_text("utf-8").splitlines()
        )
        self.assertEqual(packaged[-1], "done")
        self.assertEqual(_code(packaged), _code(repo_lines[: end + 1]))


def _code(lines):
    """A hook block minus its leading header comments: the shebang stays."""
    out = [lines[0]] if lines and lines[0].startswith("#!") else []
    rest = lines[1:] if out else list(lines)
    i = 0
    while i < len(rest) and rest[i].startswith("#"):
        i += 1
    return out + rest[i:]


class PackagedHookRuns(unittest.TestCase):
    """The packaged hooks run as subprocesses in a scratch repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = clean_env()
        self.repo = Path(self.tmp.name) / "repo"
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.repo)], check=True, env=self.env
        )
        git(self.repo, "config", "user.name", "suite", env=self.env)
        git(self.repo, "config", "user.email", "suite@korapy.invalid", env=self.env)
        (self.repo / "f").write_text("one")
        git(self.repo, "add", "f", env=self.env)
        git(self.repo, "commit", "-qm", "chore: one", env=self.env)
        (self.repo / "g").write_text("two")
        git(self.repo, "add", "g", env=self.env)
        git(self.repo, "commit", "-qm", "chore: two", env=self.env)
        base = resources.files("korapy").joinpath("hooks")
        self.pre_push = str(base.joinpath("pre-push"))
        self.commit_msg = str(base.joinpath("commit-msg"))

    def run_pre_push(self, stdin, extra_env=None):
        env = dict(self.env)
        env.update(extra_env or {})
        return subprocess.run(
            ["bash", self.pre_push],
            cwd=str(self.repo),
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
        )

    def run_commit_msg(self, message):
        target = self.repo / "MSG"
        target.write_text(message)
        return subprocess.run(
            [sys.executable, self.commit_msg, str(target)],
            cwd=str(self.repo),
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_pre_push_with_empty_stdin_passes(self):
        self.assertEqual(self.run_pre_push("").returncode, 0)

    def test_pre_push_refuses_a_non_fast_forward(self):
        old = git(self.repo, "rev-parse", "HEAD~1", env=self.env).stdout.strip()
        new = git(self.repo, "rev-parse", "HEAD", env=self.env).stdout.strip()
        line = f"refs/heads/main {old} refs/heads/main {new}\n"
        refused = self.run_pre_push(line)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refusing", refused.stderr)
        approved = self.run_pre_push(line, {"KORAPY_FORCE_PUSH_APPROVED": "1"})
        self.assertEqual(approved.returncode, 0, approved.stderr)

    def test_packaged_commit_msg_rejects_an_em_dash(self):
        proc = self.run_commit_msg("docs: one \u2014 two\n")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("em-dashes", proc.stderr)

    def test_packaged_commit_msg_accepts_a_conventional_subject(self):
        self.assertEqual(self.run_commit_msg("feat(api): add the thing\n").returncode, 0)


if __name__ == "__main__":
    unittest.main()
