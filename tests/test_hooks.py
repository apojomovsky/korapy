"""The commit-msg, pre-commit and pre-push hooks, run as git runs them."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib import resources
from pathlib import Path

from korapy import gitrun, rangescan
from tests.test_gitrun import graft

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


class PreCommitRepo(Repo):
    """A scratch repository whose commits go through the pre-commit hook."""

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


class PreCommit(PreCommitRepo):
    """The pre-commit hook gates format and staged lines, never the suite."""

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

    def test_a_replace_ref_hides_no_staged_file(self):
        def run(*args):
            result = git(self.repo, *args, env=self.env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        self.stage("notes.md", "just words\n")
        self.assertEqual(self.commit_staged().returncode, 0)
        self.stage("a.py", "VALUE   =   1\n")
        run("replace", "HEAD", run("commit-tree", "-m", "x", run("write-tree")))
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

    def test_the_hook_and_the_range_gate_report_the_same(self):
        name = "jane@" + "private.example"
        self.stage("moved.md", "same\n" * 9)
        self.stage("kept.md", "one\n")
        self.assertEqual(self.commit_staged().returncode, 0)
        git(self.repo, "mv", "moved.md", f"to-{name}", env=self.env)
        self.stage(f"empty-{name}", "")
        self.stage("odd\n" + name, "clean\n")
        self.stage("kept.md", "one\ntwo \u2014\n" + "<" * 7 + f" ours\nwrite to {name}\n")
        self.stage("a.py", "import os  # no" + "qa\n")
        hook = subprocess.run(
            [str(HOOKS / "pre-commit")],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=dict(self.env, GIT_INDEX_FILE=".git/index", PATH=self.scan_only_path()),
        )
        self.assertEqual(hook.returncode, 1)
        git(self.repo, "commit", "-q", "--no-verify", "-m", "chore: x", env=self.env)
        gate = rangescan.scan(["HEAD"], ["HEAD~1"], str(self.repo), git=gitrun.run)
        reported = [line.partition(": ")[2] for line in hook.stderr.splitlines()[:-1]]
        self.assertEqual(reported, [line.partition(": ")[2] for line in gate])
        self.assertEqual(sum(line.startswith("path ") for line in reported), 3)
        self.assertEqual(len(reported), 7)

    def scan_only_path(self):
        """A PATH whose `uv` passes the format and ruff checks, so the scan is reached."""
        tools = Path(self.tmp.name) / "tools"
        tools.mkdir()
        real = shutil.which("uv", path=self.env["PATH"])
        (tools / "uv").write_text(
            "#!/usr/bin/env bash\n"
            'case "$*" in format*|*"ruff check"*) exit 0 ;; esac\n'
            f'exec "{real}" "$@"\n'
        )
        (tools / "uv").chmod(0o755)
        return f"{tools}{os.pathsep}{self.env['PATH']}"

    def test_personal_data_in_a_staged_path_is_refused(self):
        name = "jane@" + "private.example"
        self.stage("a.md", "base\n")
        self.assertEqual(self.commit_staged().returncode, 0)
        git(self.repo, "mv", "a.md", name, env=self.env)
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn(f"pre-commit: path {name}: personal-data: email address", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        git(self.repo, "commit", "-q", "--no-verify", "-m", "chore: x", env=self.env)
        # Changed in place, the path is not news.
        self.stage(name, "more\n")
        self.assertEqual(self.commit_staged().returncode, 0)

    def stage_bytes(self, name, data):
        (self.repo / name).write_bytes(data)
        self.assertEqual(git(self.repo, "add", name, env=self.env).returncode, 0)

    def test_a_staged_em_dash_in_a_binary_looking_file_is_refused(self):
        from tests.test_addedlines import BINARY_LOOKING

        for name, (attributes, config, start) in BINARY_LOOKING.items():
            with self.subTest(name=name):
                self.stage(".gitattributes", attributes)
                if config:
                    git(self.repo, "config", *config, env=self.env)
                self.stage_bytes("a.md", start + "one \u2014\n".encode())
                r = self.commit_staged()
                self.assertEqual(r.returncode, 1)
                self.assertIn("pre-commit: a.md:2: em-dash", r.stderr)
                if config:
                    git(self.repo, "config", "--unset", config[0], env=self.env)

    def test_a_staged_blob_passes_unless_it_holds_personal_data(self):
        from tests.test_addedlines import BLOB

        noise = BLOB + "\u2014\n".encode() + b"=" * 7 + b"\n"
        self.stage_bytes("a.png", noise)
        r = self.commit_staged()
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        self.stage_bytes("a.png", noise + b"\xff\x00/" + b"home/someone/x\x00")
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("personal-data: home path", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_staged_foreign_email_is_refused(self):
        content = 'CONTACT = "USER_AT_HOST"\n'.replace("USER_AT_HOST", "jane@" + "private.example")
        self.stage("a.py", content)
        r = self.commit_staged()
        self.assertEqual(r.returncode, 1)
        self.assertIn("personal-data", r.stderr)


class CommitForms(PreCommitRepo):
    """Every form of `git commit` is scanned on the content it commits.

    Git builds `commit -a` and `commit PATH` in a temporary index, so the
    repository's own index says nothing about what those two commit.
    """

    DASH = "one \u2014 two\n"
    CLEAN = "one, two\n"
    MARKER = "<" * 7 + " ours\n"
    EMAIL = "write to jane@" + "private.example\n"

    def setUp(self):
        super().setUp()
        for name in ("a.md", "b.md"):
            self.stage(name, "base\n")
        self.stage("a.py", "VALUE = 1\n")
        self.assert_passes(self.commit_staged())

    def write(self, name, text):
        (self.repo / name).write_text(text, encoding="utf-8")

    def run_commit(self, *args, cwd=None):
        return git(cwd or self.repo, "commit", "-q", "-m", "chore: x", *args, env=self.env)

    def head(self):
        return git(self.repo, "rev-parse", "HEAD", env=self.env).stdout

    def assert_passes(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)

    def assert_refused(self, result, reason):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(reason, result.stderr)

    def test_each_form_refuses_an_em_dash_and_passes_a_clean_change(self):
        forms = {
            "plain": (True, ()),
            "all": (False, ("-a",)),
            "path": (False, ("a.md",)),
            "separated path": (False, ("--", "a.md")),
            "include": (False, ("-i", "a.md")),
            "only": (False, ("-o", "a.md")),
            "amend staged": (True, ("--amend",)),
            "amend all": (False, ("--amend", "-a")),
            "amend path": (False, ("--amend", "a.md")),
        }
        for name, (add, args) in forms.items():
            with self.subTest(form=name):
                before = self.head()
                for text, refused in ((self.DASH, True), (f"{name}: {self.CLEAN}", False)):
                    self.write("a.md", text)
                    if add:
                        git(self.repo, "add", "a.md", env=self.env)
                    result = self.run_commit(*args)
                    if refused:
                        self.assert_refused(result, "pre-commit: a.md:1: em-dash")
                        self.assertEqual(self.head(), before)
                    else:
                        self.assert_passes(result)
                        self.assertNotEqual(self.head(), before)

    def test_a_marker_and_personal_data_are_refused_in_an_unstaged_change(self):
        cases = ((self.MARKER, "conflict-marker"), (self.EMAIL, "personal-data"))
        for text, rule in cases:
            for args in (("-a",), ("a.md",)):
                with self.subTest(rule=rule, args=args):
                    self.write("a.md", text)
                    self.assert_refused(self.run_commit(*args), rule)

    def test_the_python_checks_run_on_an_unstaged_change(self):
        cases = (("VALUE   =   1\n", "format check"), ("import os\n", "ruff check"))
        for text, reason in cases:
            for args in (("-a",), ("a.py",)):
                with self.subTest(reason=reason, args=args):
                    self.write("a.py", text)
                    self.assert_refused(self.run_commit(*args), reason)

    def test_an_unstaged_em_dash_outside_the_commit_does_not_block(self):
        self.write("b.md", self.DASH)
        self.write("a.md", "first\n")
        self.assert_passes(self.run_commit("a.md"))
        self.write("a.md", "second\n")
        self.assert_passes(self.run_commit("-i", "a.md"))
        self.stage("a.md", "third\n")
        self.assert_passes(self.commit_staged())

    def test_a_staged_em_dash_blocks_only_a_form_that_commits_it(self):
        self.stage("b.md", self.DASH)
        self.write("a.md", self.CLEAN)
        self.assert_refused(self.run_commit("-i", "a.md"), "pre-commit: b.md:1: em-dash")
        self.assert_passes(self.run_commit("a.md"))
        self.write("a.md", "again\n")
        self.assert_passes(self.run_commit("-o", "a.md"))
        self.assert_refused(self.commit_staged(), "pre-commit: b.md:1: em-dash")

    def test_a_commit_with_no_change_passes(self):
        self.write("b.md", self.DASH)
        self.assert_passes(self.run_commit("--allow-empty"))
        self.assert_passes(self.run_commit("--amend", "--allow-empty"))

    def test_an_empty_first_commit_passes(self):
        fresh = Path(self.tmp.name) / "fresh"
        subprocess.run(["git", "init", "-q", str(fresh)], check=True, env=self.env)
        hooks = str(Path(self.tmp.name) / "hooks")
        git(fresh, "config", "core.hooksPath", hooks, env=self.env)
        self.assert_passes(self.run_commit("--allow-empty", cwd=fresh))

    def test_a_path_commit_from_a_subdirectory_is_scanned(self):
        (self.repo / "sub").mkdir()
        self.stage("sub/c.md", "base\n")
        self.assert_passes(self.commit_staged())
        self.write("sub/c.md", self.DASH)
        result = self.run_commit("c.md", cwd=self.repo / "sub")
        self.assert_refused(result, "pre-commit: sub/c.md:1: em-dash")

    def linked_worktree(self):
        linked = Path(self.tmp.name) / "linked"
        added = git(self.repo, "worktree", "add", "-q", str(linked), env=self.env)
        self.assert_passes(added)
        return linked

    def test_a_linked_worktree_is_scanned(self):
        linked = self.linked_worktree()
        (linked / "a.md").write_text(self.DASH, encoding="utf-8")
        for args in (("-a",), ("a.md",)):
            with self.subTest(args=args):
                self.assert_refused(self.run_commit(*args, cwd=linked), "a.md:1: em-dash")

    def conflicted_merge(self):
        git(self.repo, "checkout", "-q", "-b", "side", env=self.env)
        self.write("a.md", "side\n")
        self.assert_passes(self.run_commit("-a"))
        git(self.repo, "checkout", "-q", "master", env=self.env)
        self.write("a.md", "main\n")
        self.assert_passes(self.run_commit("-a"))
        merge = git(self.repo, "merge", "-q", "side", env=self.env)
        self.assertNotEqual(merge.returncode, 0)

    def test_a_merge_resolution_is_scanned(self):
        self.conflicted_merge()
        self.assert_refused(self.run_commit("-a"), "conflict-marker")
        self.stage("a.md", self.DASH)
        self.assert_refused(self.commit_staged(), "em-dash")
        self.stage("a.md", "both\n")
        self.assert_passes(self.commit_staged())
        parents = git(self.repo, "rev-parse", "HEAD^@", env=self.env).stdout.split()
        self.assertEqual(len(parents), 2)

    def test_an_index_the_hook_cannot_read_refuses_the_commit(self):
        corrupt = Path(self.tmp.name) / "corrupt"
        corrupt.write_text("not an index")
        # Git still lists names from an index cut inside an entry, so only
        # the second diff, the scanned one, fails on it.
        cut = Path(self.tmp.name) / "cut"
        self.stage("a.md", self.DASH)
        cut.write_bytes((self.repo / ".git" / "index").read_bytes()[:60])
        unread = "pre-commit: cannot read the index"
        cases = {
            "unset": ({}, unread),
            "empty": ({"GIT_INDEX_FILE": ""}, unread),
            "missing": ({"GIT_INDEX_FILE": str(Path(self.tmp.name) / "missing")}, unread),
            "corrupt": ({"GIT_INDEX_FILE": str(corrupt)}, unread),
            "cut": ({"GIT_INDEX_FILE": str(cut)}, "pre-commit: staged scan refused"),
        }
        for name, (extra, reason) in cases.items():
            with self.subTest(index=name):
                result = subprocess.run(
                    [str(HOOKS / "pre-commit")],
                    cwd=self.repo,
                    capture_output=True,
                    text=True,
                    env=dict(self.env, **extra),
                )
                self.assert_refused(result, reason)

    def test_the_checks_inherit_no_repository_variable(self):
        # The index is for the hook's own two reads: a check that inherited
        # it, or GIT_DIR, would act on the repository being committed.
        tools = Path(self.tmp.name) / "tools"
        tools.mkdir()
        log = Path(self.tmp.name) / "calls"
        (tools / "uv").write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$1 ${{GIT_INDEX_FILE+index}}${{GIT_DIR+dir}}" >>"{log}"\n'
            'case "$*" in *python*) cat >/dev/null ;; esac\n'
        )
        (tools / "uv").chmod(0o755)
        linked = self.linked_worktree()
        (linked / "a.py").write_text("VALUE = 2\n")
        self.env["PATH"] = f"{tools}{os.pathsep}{self.env['PATH']}"
        self.assert_passes(self.run_commit("-a", cwd=linked))
        self.assertEqual(log.read_text().splitlines(), ["format ", "run ", "run "])

    def test_the_hook_is_executable(self):
        self.assertTrue(os.access(HOOKS / "pre-commit", os.X_OK))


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


class RefsFile(Repo):
    """The hook reads the pushed refs back from a file: a lost write is no pass."""

    hooks = ("pre-push",)

    @unittest.skipIf(os.geteuid() == 0, "root writes a read-only file")
    def test_a_refs_file_that_cannot_be_written_refuses_the_push(self):
        root = Path(self.tmp.name)
        saved = root / "saved"
        saved.touch(mode=0o444)
        shims = root / "shims"
        shims.mkdir()
        (shims / "mktemp").write_text(f"#!/bin/sh\necho '{saved}'\n")
        (shims / "mktemp").chmod(0o755)
        src = Path(__file__).resolve().parent.parent / "src"
        env = dict(
            self.env,
            PATH=f"{shims}{os.pathsep}{self.env['PATH']}",
            PYTHONPATH=str(src),
            KORAPY_CACHE=str(root / "cache"),
        )
        remote = root / "remote.git"
        git(self.repo, "init", "-q", "--bare", str(remote), env=self.env)
        self.assertEqual(self.commit("write to jane@" + "private.example").returncode, 0)
        r = git(self.repo, "push", "-q", str(remote), "master", env=env)
        self.assertNotEqual(r.returncode, 0, "the push went through")
        self.assertIn("pre-push: cannot save the pushed refs", r.stderr)

    def test_the_hook_names_the_base_the_scan_names(self):
        text = (HOOKS / "pre-push").read_text()
        self.assertIn(f'git merge-base "$to" {rangescan.BASE} ', text)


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

    def test_a_fresh_proof_does_not_skip_the_range_scan(self):
        # The proof is about a tree; the scan is about the commits.
        self.commit("chore: \u2014", name="h")
        self.commit("chore: clean", name="h")
        self.write_stamp()
        r = self.push("origin", "master")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("h:1: em-dash", r.stderr)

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


class UnhookedCommits(PreCommitRepo):
    """Git commands that commit without `pre-commit`: the push is refused."""

    hooks = ("pre-commit", "pre-push")

    LINES = (
        ("conflict-marker", "<" * 7 + " ours\n"),
        ("personal-data", "write to jane@" + "private.example\n"),
    )

    def setUp(self):
        super().setUp()
        cache = Path(self.tmp.name) / "cache"
        cache.mkdir()
        self.env = dict(self.env, KORAPY_CACHE=str(cache), GIT_EDITOR="true")
        remote = Path(self.tmp.name) / "remote.git"
        self.run_git("init", "-q", "--bare", str(remote))
        self.run_git("remote", "add", "origin", str(remote))
        self.write("a.md", "base\n")
        self.run_git("push", "-q", "origin", "master")

    def run_git(self, *args):
        result = git(self.repo, *args, env=self.env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def write(self, name, text, *options):
        self.stage(name, text)
        self.run_git("commit", "-q", "-m", "chore: x", *options)

    def rebase_continue(self, text):
        self.run_git("checkout", "-q", "-B", "side", "origin/master")
        self.write("a.md", "side\n")
        self.run_git("checkout", "-q", "topic")
        self.write("a.md", "topic\n")
        self.assertNotEqual(git(self.repo, "rebase", "side", env=self.env).returncode, 0)
        self.stage("a.md", text)
        self.run_git("rebase", "--continue")

    def rebase_edit(self, text):
        self.write("a.md", "topic\n")
        env = dict(self.env, GIT_SEQUENCE_EDITOR="sed -i s/^pick/edit/")
        stopped = git(self.repo, "rebase", "-i", "HEAD~1", env=env)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.stage("a.md", text)
        self.run_git("rebase", "--continue")

    def side_commit(self, text):
        self.run_git("checkout", "-q", "-B", "side", "origin/master")
        self.write("b.md", text, "--no-verify")
        self.run_git("checkout", "-q", "topic")
        self.write("c.md", "topic\n")

    def am(self, text):
        self.side_commit(text)
        patch = Path(self.tmp.name) / "patch"
        patch.write_text(self.run_git("format-patch", "-1", "--stdout", "side"))
        self.run_git("am", "-q", str(patch))

    def cherry_pick(self, text):
        self.side_commit(text)
        self.run_git("cherry-pick", "side")

    def merge(self, text):
        self.side_commit(text)
        self.run_git("merge", "-q", "--no-edit", "side")

    def test_each_command_is_refused_at_the_push(self):
        commands = (self.rebase_continue, self.rebase_edit, self.am, self.cherry_pick, self.merge)
        for command in commands:
            for rule, text in self.LINES:
                with self.subTest(command=command.__name__, rule=rule):
                    self.run_git("checkout", "-q", "-B", "topic", "origin/master")
                    command(text)
                    target = f"topic:refs/heads/{command.__name__}-{rule}"
                    result = git(self.repo, "push", "-q", "origin", target, env=self.env)
                    self.assertNotEqual(result.returncode, 0, "the push went through")
                    self.assertRegex(result.stderr, rf"pre-push: commit \w+: [ab]\.md:1: {rule}")
                    self.assertEqual(self.run_git("ls-remote", "origin", target[6:]), "")

    def test_a_path_that_skipped_the_hook_is_refused_at_the_push(self):
        name = "jane@" + "private.example"
        self.run_git("checkout", "-q", "-B", "topic", "origin/master")
        self.write(name, "", "--no-verify")
        result = git(self.repo, "push", "-q", "origin", "topic", env=self.env)
        self.assertNotEqual(result.returncode, 0, "the push went through")
        self.assertRegex(result.stderr, rf"pre-push: commit \w+: path {name}: personal-data")

    def test_a_clean_merge_is_pushed(self):
        self.run_git("checkout", "-q", "-B", "topic", "origin/master")
        self.merge("clean\n")
        self.run_git("push", "-q", "origin", "topic")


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

    def test_every_hook_reads_history_like_the_runner(self):
        ((name, value),) = gitrun.NO_GRAFTS.items()
        packaged = resources.files("korapy").joinpath("hooks/pre-push").read_text("utf-8")
        hooks = [(HOOKS / hook).read_text("utf-8") for hook in ("pre-commit", "pre-push")]
        for text in (packaged, *hooks):
            reads = [line for line in text.splitlines() if gitrun.REAL_OBJECTS in line]
            self.assertEqual(len(reads), 1)
            self.assertIn(f"{name}={value} ", reads[0])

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

    def test_a_replace_ref_hides_no_force_push(self):
        def rev(name):
            return git(self.repo, "rev-parse", name, env=self.env).stdout.strip()

        remote = rev("HEAD")
        amended = git(self.repo, "commit", "-q", "--amend", "-m", "chore: three", env=self.env)
        self.assertEqual(amended.returncode, 0, amended.stderr)
        rewritten = rev("HEAD")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "chore: four", env=self.env)
        child = git(self.repo, "commit-tree", "-p", remote, "-m", "x", "HEAD^{tree}", env=self.env)
        replaced = git(self.repo, "replace", rewritten, child.stdout.strip(), env=self.env)
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        proc = self.run_pre_push(f"refs/heads/x {rewritten} refs/heads/x {remote}\n")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("refusing a force push", proc.stderr)

    def test_a_graft_hides_no_force_push(self):
        def rev(name):
            return git(self.repo, "rev-parse", name, env=self.env).stdout.strip()

        remote = rev("HEAD")
        amended = git(self.repo, "commit", "-q", "--amend", "-m", "chore: three", env=self.env)
        self.assertEqual(amended.returncode, 0, amended.stderr)
        rewritten = rev("HEAD")
        graft(str(self.repo), rewritten, remote)
        proc = self.run_pre_push(f"refs/heads/x {rewritten} refs/heads/x {remote}\n")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("refusing a force push", proc.stderr)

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
