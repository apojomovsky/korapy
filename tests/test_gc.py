"""Tests for korapy.gc: the plan-only hygiene audit.

Every fixture is a real temp git repo (local only, no network, no real
clones, no gh). The forge and removal seams are fakes; a guard test pins
that both stay required arguments with no default. The real removal seam
is parked behind `_REAL_PRODUCTION_REMOVE` and replaced at module level
with `_forbidden_remove`, so any test reaching it by accident fails;
`_run_gc` patches in a contained fake, and exactly one test named
`test_real_production_remove_contained_to_temp_dir` exercises the real
seam, only against temp dirs.
"""

import argparse
import dataclasses
import inspect
import io
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import diffscope, forge, gc, gccli, gitrun, worktrees
from korapy.gitenv import clean_env
from tests.test_forge import FakeForge, make_pr
from tests.test_gitrun import stub_git

BASE = "master"

_REAL_PRODUCTION_REMOVE = gccli.production_remove


def _REAL_GIT(args, cwd):
    return gitrun.run(args, cwd)


def _forbidden_remove(repo: str, root_real: str, cache_root=None) -> Callable[[str], None]:
    def remove(path: str) -> None:
        raise AssertionError("tests must not reach the real removal seam")

    return remove


gccli.production_remove = _forbidden_remove  # ty: ignore[invalid-assignment]


def _scrub_git_env(test):
    env = mock.patch.dict(os.environ)
    env.start()
    test.addCleanup(env.stop)
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        del os.environ[name]


class Repo:
    """A real temp git repo plus a file-path bare remote."""

    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.path = self.tmp.name
        self.git("init", "-q", "-b", BASE)
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@t")
        self.write("base.txt", "base\n")
        self.git("add", "-A")
        self.commit("base commit")
        self.bare = os.path.join(self.tmp.name + "-bare")
        os.makedirs(self.bare)
        self.git("init", "-q", "--bare", cwd=self.bare)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=self.path if cwd is None else cwd,
            capture_output=True,
            text=True,
            env=clean_env(),
        )

    def commit(self, msg):
        proc = self.git("commit", "-q", "-m", msg)
        assert proc.returncode == 0, proc.stderr

    def write(self, rel, text):
        full = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(text)

    def checkout(self, branch, new=False):
        args = ["checkout", "-q"]
        if new:
            args.append("-b")
        args.append(branch)
        proc = self.git(*args)
        assert proc.returncode == 0, proc.stderr

    def add_origin(self):
        proc = self.git("remote", "add", "origin", self.bare)
        assert proc.returncode == 0, proc.stderr

    def push(self, branch, delete=False):
        if delete:
            proc = self.git("push", "-q", "origin", "--delete", branch)
        else:
            proc = self.git("push", "-q", "-u", "origin", branch)
        assert proc.returncode == 0, proc.stderr

    def worktrees_root(self):
        return os.path.join(self.path, ".worktrees")

    def categories(self, **kwargs):
        kwargs.setdefault("base", BASE)
        kwargs.setdefault("pr_index", {})
        return {a.branch.name: a.category for a in gc.audit_branches(self.path, **kwargs)}


class GcTest(unittest.TestCase):
    def setUp(self):
        _scrub_git_env(self)
        self.repo = Repo(self)

    # -- branch categories ------------------------------------------------

    def test_merged_branch_is_landed(self):
        self.repo.checkout("done", new=True)
        self.repo.write("done.txt", "done\n")
        self.repo.git("add", "-A")
        self.repo.commit("ship done")
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.git("merge", "-q", "done").returncode, 0)
        self.assertEqual(self.repo.categories()["done"], gc.LANDED)

    def test_squash_merged_branch_is_superseded(self):
        self.repo.checkout("sq", new=True)
        self.repo.write("sq.txt", "sq\n")
        self.repo.git("add", "-A")
        self.repo.commit("add widget")
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.git("merge", "--squash", "sq").returncode, 0)
        # Same subject, different body: same-second commits must not collapse
        # to one hash, or the branch would read as landed instead of superseded.
        self.assertEqual(
            self.repo.git("commit", "-q", "-m", "add widget", "-m", "squashed").returncode, 0
        )
        cats = self.repo.categories()
        self.assertEqual(cats["sq"], gc.SUPERSEDED)

    def test_merged_pr_beats_no_upstream(self):
        self.repo.checkout("shipped", new=True)
        self.repo.write("s.txt", "s\n")
        self.repo.git("add", "-A")
        self.repo.commit("unique shipped work")
        self.repo.checkout(BASE)
        cats = self.repo.categories(pr_index={"shipped": "merged"})
        self.assertEqual(cats["shipped"], gc.MERGED_PR)

    def test_open_pr_is_not_merged(self):
        self.repo.checkout("openwork", new=True)
        self.repo.write("o.txt", "o\n")
        self.repo.git("add", "-A")
        self.repo.commit("open work")
        self.repo.checkout(BASE)
        cats = self.repo.categories(pr_index={"openwork": "open"})
        self.assertEqual(cats["openwork"], gc.NO_UPSTREAM)

    def test_pushed_branch_is_live_remote(self):
        self.repo.add_origin()
        self.repo.checkout("live", new=True)
        self.repo.write("l.txt", "l\n")
        self.repo.git("add", "-A")
        self.repo.commit("live work")
        self.repo.push("live")
        self.repo.checkout(BASE)
        self.repo.git("fetch", "-q", "origin")
        self.assertEqual(self.repo.categories()["live"], gc.LIVE_REMOTE)

    def test_never_pushed_branch_is_no_upstream(self):
        self.repo.checkout("local", new=True)
        self.repo.write("x.txt", "x\n")
        self.repo.git("add", "-A")
        self.repo.commit("local only")
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.categories()["local"], gc.NO_UPSTREAM)

    def test_deleted_remote_without_evidence_is_unknown(self):
        self.repo.add_origin()
        self.repo.checkout("vanished", new=True)
        self.repo.write("v.txt", "v\n")
        self.repo.git("add", "-A")
        self.repo.commit("vanished work")
        self.repo.push("vanished")
        self.repo.push("vanished", delete=True)
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.categories()["vanished"], gc.UNKNOWN)

    def test_current_branch_is_never_audited(self):
        self.repo.checkout("here", new=True)
        self.repo.write("h.txt", "h\n")
        self.repo.git("add", "-A")
        self.repo.commit("here")
        names = [a.branch.name for a in gc.audit_branches(self.repo.path, base=BASE, pr_index={})]
        self.assertNotIn("here", names)

    def test_delete_command_uses_dash_lowercase(self):
        self.repo.checkout("done", new=True)
        self.repo.write("done.txt", "d\n")
        self.repo.git("add", "-A")
        self.repo.commit("ship done")
        self.repo.checkout(BASE)
        self.repo.git("merge", "-q", "done")
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        text = gc.format_plan(plan)
        self.assertIn("git branch -d done", text)
        self.assertNotIn("git branch -D", text)

    def test_no_delete_command_for_do_not_touch(self):
        self.repo.checkout("local", new=True)
        self.repo.write("x.txt", "x\n")
        self.repo.git("add", "-A")
        self.repo.commit("local only")
        self.repo.checkout(BASE)
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        text = gc.format_plan(plan)
        self.assertIn("local", text)
        self.assertNotIn("git branch -d local", text)

    # -- base resolver -----------------------------------------------------

    def test_default_base_is_diffscopes(self):
        self.assertEqual(diffscope.default_base(), diffscope.BASE)
        plan = gc.plan(self.repo.path, pr_index={}, root=".worktrees/")
        self.assertEqual(plan.base, diffscope.default_base())

    def test_a_short_base_is_resolved_in_the_audited_repository(self):
        # The working directory is another repository, without this branch.
        self.repo.git("branch", "only-here")
        self.repo.git("tag", "only-here")
        plan = gc.plan(self.repo.path, base="only-here", pr_index={}, root=".worktrees/")
        self.assertEqual(plan.base, "refs/heads/only-here")

    def test_missing_base_fails_closed_with_a_note(self):
        plan = gc.plan(self.repo.path, pr_index={}, root=".worktrees/")
        self.assertFalse(plan.base_ok)
        self.assertIn("base ref origin/master does not", gc.format_plan(plan))
        self.assertEqual(gc.plan_dict(plan)["base"], "origin/master")

    # -- worktree root ------------------------------------------------------

    def test_root_goes_through_worktrees(self):
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        main = self.repo.git("rev-parse", "--show-toplevel").stdout.strip()
        self.assertEqual(plan.root, worktrees.root(main, ".worktrees/"))

    # -- registered worktrees ----------------------------------------------

    def _add_worktree(self, name, branch):
        dest = os.path.join(".worktrees", name)
        proc = self.repo.git("worktree", "add", dest, "-b", branch)
        assert proc.returncode == 0, proc.stderr
        return os.path.join(self.repo.path, dest)

    def _land(self, branch):
        self.repo.checkout(branch, new=True)
        self.repo.write(f"{branch}.txt", f"{branch}\n")
        self.repo.git("add", "-A")
        self.repo.commit(f"ship {branch}")
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.git("merge", "-q", branch).returncode, 0)

    def test_clean_landed_worktree_is_planned(self):
        self._land("wt1")
        self._add_worktree("1-wt", "on-wt1")
        plan = gc.plan(self.repo.path, base=BASE, pr_index={"on-wt1": "merged"}, root=".worktrees/")
        rows = [r for r in plan.registered if r.planned]
        self.assertEqual([(os.path.basename(r.path), r.branch) for r in rows], [("1-wt", "on-wt1")])

    def test_dirty_worktree_is_kept(self):
        self._land("wt2")
        path = self._add_worktree("2-wt", "on-wt2")
        with open(os.path.join(path, "dirty.txt"), "w", encoding="utf-8") as handle:
            handle.write("uncommitted\n")
        plan = gc.plan(self.repo.path, base=BASE, pr_index={"on-wt2": "merged"}, root=".worktrees/")
        rows = {os.path.basename(r.path): r for r in plan.registered}
        self.assertFalse(rows["2-wt"].planned)
        self.assertIn("dirty", rows["2-wt"].reason)

    def test_worktree_with_unpushed_commits_is_kept(self):
        self.repo.checkout("ahead", new=True)
        self.repo.write("a.txt", "a\n")
        self.repo.git("add", "-A")
        self.repo.commit("ahead of base")
        self.repo.checkout(BASE)
        self._add_worktree("3-wt", "on-ahead")
        self.repo.git(
            "checkout", "-q", "on-ahead", cwd=os.path.join(self.repo.path, ".worktrees", "3-wt")
        )
        proc = self.repo.git(
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "extra local",
            cwd=os.path.join(self.repo.path, ".worktrees", "3-wt"),
        )
        assert proc.returncode == 0, proc.stderr
        plan = gc.plan(
            self.repo.path, base=BASE, pr_index={"on-ahead": "merged"}, root=".worktrees/"
        )
        rows = {os.path.basename(r.path): r for r in plan.registered}
        self.assertFalse(rows["3-wt"].planned)
        self.assertIn("unpushed", rows["3-wt"].reason)

    def test_symlink_escaping_root_is_refused(self):
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        marker = os.path.join(outside, "keep.txt")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("outside\n")
        os.makedirs(self.repo.worktrees_root(), exist_ok=True)
        os.symlink(outside, os.path.join(self.repo.worktrees_root(), "evil"))
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertEqual(len(plan.dangling), 0)
        self.assertEqual(len(plan.refused), 1)
        removed = []
        _, result = gc.apply(
            self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=removed.append
        )
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isfile(marker))

    # -- dangling dirs and prune --------------------------------------------

    def _dangling(self, name="stale"):
        os.makedirs(self.repo.worktrees_root(), exist_ok=True)
        path = os.path.join(self.repo.worktrees_root(), name)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: /nonexistent/admin/worktrees/stale\n")
        return path

    def test_dangling_dir_planned_but_untouched_without_apply(self):
        path = self._dangling()
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertIn(path, [d.path for d in plan.dangling if d.planned])
        self.assertTrue(os.path.isfile(os.path.join(path, ".git")))

    def test_dangling_dir_removed_only_with_apply(self):
        path = self._dangling()
        removed = []
        gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertTrue(os.path.isdir(path))
        _, result = gc.apply(
            self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=removed.append
        )
        self.assertEqual(removed, [path])
        for entry in removed:
            shutil.rmtree(entry, ignore_errors=True)
        self.assertFalse(os.path.exists(path))
        self.assertIn(path, result.removed)

    def test_nonempty_dangling_dir_without_git_proof_is_kept(self):
        path = self._dangling()
        with open(os.path.join(path, "notes.txt"), "w", encoding="utf-8") as handle:
            handle.write("someone left this\n")
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        rows = {d.path: d for d in plan.dangling}
        self.assertFalse(rows[path].planned)

    def test_stale_worktree_entry_is_pruned(self):
        self.repo.checkout("tmpbr", new=True)
        self.repo.write("t.txt", "t\n")
        self.repo.git("add", "-A")
        self.repo.commit("tmp")
        self.repo.checkout(BASE)
        dest = os.path.join(self.repo.path, ".worktrees", "prune-me")
        proc = self.repo.git("worktree", "add", dest, "tmpbr")
        assert proc.returncode == 0, proc.stderr
        shutil.rmtree(dest)
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertTrue(plan.prune)
        _, result = gc.apply(
            self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=lambda p: None
        )
        self.assertTrue(result.pruned)
        rerun = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertFalse(rerun.prune)

    def test_plan_changes_nothing(self):
        self._land("keepme")
        self._dangling()
        before_branches = self.repo.git("branch", "--format=%(refname:short)").stdout
        before_trees = self.repo.git("worktree", "list", "--porcelain").stdout
        before_dirs = sorted(os.listdir(self.repo.worktrees_root()))
        gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        self.assertEqual(
            self.repo.git("branch", "--format=%(refname:short)").stdout, before_branches
        )
        self.assertEqual(self.repo.git("worktree", "list", "--porcelain").stdout, before_trees)
        self.assertEqual(sorted(os.listdir(self.repo.worktrees_root())), before_dirs)

    # -- seams have no default ------------------------------------------------

    def test_forge_and_removal_seams_are_required(self):
        for func in (gc.audit_branches, gc.plan):
            params = inspect.signature(func).parameters
            self.assertIn("pr_index", params)
            self.assertIs(params["pr_index"].default, inspect.Parameter.empty)
        params = inspect.signature(gc.apply).parameters
        for name in ("pr_index", "remove"):
            self.assertIn(name, params)
            self.assertIs(params[name].default, inspect.Parameter.empty)

    def test_empty_forge_says_so_and_never_fires_merged(self):
        self.repo.checkout("shipped", new=True)
        self.repo.write("s.txt", "s\n")
        self.repo.git("add", "-A")
        self.repo.commit("shipped work")
        self.repo.checkout(BASE)
        plan = gc.plan(
            self.repo.path,
            base=BASE,
            pr_index=gccli.empty_pr_index(),
            root=".worktrees/",
            forge_note=gccli.NO_ORIGIN_NOTE,
        )
        cats = {a.branch.name: a.category for a in plan.audits}
        self.assertNotEqual(cats["shipped"], gc.MERGED_PR)
        self.assertIn("merged-pr never fires", gc.format_plan(plan))
        body = json.loads(gccli.plan_json(plan))
        self.assertIn("merged-pr never fires", body["forge_note"])

    def test_live_pr_index_without_origin_is_empty(self):
        index, note = gccli.live_pr_index(self.repo.path)
        self.assertEqual(index, {})
        self.assertIn("merged-pr never fires", note)

    def test_live_pr_index_reads_origin_through_the_forge(self):
        self.repo.git("remote", "add", "origin", "git@github.com:acme/lib.git")
        fake = FakeForge(
            pulls=[make_pr(head_ref="shipped", state="merged")],
            index={"shipped": "merged"},
        )
        index, note = gccli.live_pr_index(self.repo.path, _forge=fake)
        self.assertEqual(index, {"shipped": "merged"})
        self.assertIsNone(note)
        self.assertEqual(fake.requested, [("acme/lib",)])

    def test_live_pr_index_falls_back_when_the_forge_is_down(self):
        self.repo.git("remote", "add", "origin", "git@github.com:acme/lib.git")

        class Down:
            def pr_index(self, repo):
                raise forge.ForgeError("down")

        index, note = gccli.live_pr_index(self.repo.path, _forge=Down())
        self.assertEqual(index, {})
        self.assertIn("merged-pr never fires", note)

    def test_merged_branch_from_the_forge_fires_through_the_verb(self):
        self.repo.checkout("shipped", new=True)
        self.repo.write("s.txt", "s\n")
        self.repo.git("add", "-A")
        self.repo.commit("shipped work")
        self.repo.checkout(BASE)
        with mock.patch.object(gccli, "live_pr_index", return_value=({"shipped": "merged"}, None)):
            code, out = self._run_gc(self._args(json=True))
        self.assertEqual(code, 0)
        cats = {b["name"]: b["category"] for b in json.loads(out)["branches"]}
        self.assertEqual(cats["shipped"], gc.MERGED_PR)

    # -- exit codes via the verb ----------------------------------------------

    def _args(self, **overrides):
        base = {"repo": self.repo.path, "json": False, "apply": False}
        base.update(overrides)
        return argparse.Namespace(**base)

    def _run_gc(self, args, removed=None):
        if removed is None:
            removed = []
        root = os.path.realpath(self.repo.worktrees_root())

        def fake_factory(repo, root_real, cache_root=None):
            def remove(path):
                real = os.path.realpath(path)
                assert real != root and real.startswith(root + os.sep), (
                    f"fake removal escapes the root: {path}"
                )
                removed.append(path)
                shutil.rmtree(path, ignore_errors=True)

            return remove

        out = io.StringIO()
        with redirect_stdout(out):
            with mock.patch.dict(os.environ, {"BASE_REF": BASE}):
                with mock.patch.object(
                    gccli.settings, "load", return_value={"git.worktrees": ".worktrees/"}
                ):
                    with mock.patch.object(gccli.settings, "find_root", return_value=None):
                        with mock.patch.object(gccli, "production_remove", new=fake_factory):
                            code = gccli.cmd_gc(args)
        return code, out.getvalue()

    def test_nothing_to_do_on_a_fresh_repo(self):
        code, out = self._run_gc(self._args())
        self.assertEqual(code, 1)
        self.assertIn("nothing to do", out)

    def test_plan_prints_and_exits_zero(self):
        self._land("done")
        code, out = self._run_gc(self._args())
        self.assertEqual(code, 0)
        self.assertIn("git branch -d done", out)

    def test_json_plan_parses(self):
        self._land("done")
        code, out = self._run_gc(self._args(json=True))
        self.assertEqual(code, 0)
        body = json.loads(out)
        self.assertEqual(body["base"], BASE)
        cats = {b["name"]: b["category"] for b in body["branches"]}
        self.assertEqual(cats["done"], gc.LANDED)

    def test_not_a_repo_is_unreachable(self):
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty, True)
        with mock.patch.object(
            gccli.settings, "load", return_value={"git.worktrees": ".worktrees/"}
        ):
            with mock.patch.object(gccli.settings, "find_root", return_value=None):
                code = gccli.cmd_gc(argparse.Namespace(repo=empty, json=False, apply=False))
        self.assertEqual(code, 3)

    def test_apply_removes_dangling_through_the_verb(self):
        path = self._dangling()
        removed = []
        code, _ = self._run_gc(self._args(apply=True), removed=removed)
        self.assertEqual(code, 0)
        self.assertEqual(removed, [path])
        self.assertFalse(os.path.exists(path))

    def test_registered_escape_between_plan_and_apply_is_kept(self):
        self._land("wt-esc")
        path = self._add_worktree("esc-wt", "on-esc")
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        real_row = gc._registered_row

        def swapping(repo, base, wt_path, branch, categories, run):
            row = real_row(repo, base, wt_path, branch, categories, run)
            if wt_path == path and row.planned:
                shutil.rmtree(wt_path)
                os.symlink(outside, wt_path)
                return gc.RegisteredRow(wt_path, branch, row.category, True, row.reason)
            return row

        removed = []
        with mock.patch.object(gc, "_registered_row", side_effect=swapping):
            _, result = gc.apply(
                self.repo.path,
                base=BASE,
                pr_index={"on-esc": "merged"},
                root=".worktrees/",
                remove=removed.append,
            )
        self.assertEqual(removed, [])
        kept = dict(result.kept)
        self.assertIn(path, kept)
        self.assertIn("escapes", kept[path])
        self.assertTrue(os.path.isdir(outside))

    def test_json_apply_stdout_is_one_document(self):
        path = self._dangling()
        removed = []
        code, out = self._run_gc(self._args(json=True, apply=True), removed=removed)
        self.assertEqual(code, 0)
        body = json.loads(out)
        self.assertEqual(body["applied"]["removed"], [path])
        self.assertEqual(removed, [path])
        self.assertFalse(os.path.exists(path))

    def test_repo_subdir_resolves_to_toplevel(self):
        path = self._dangling()
        sub = os.path.join(self.repo.path, "sub")
        os.makedirs(sub)
        removed = []
        code, _ = self._run_gc(self._args(repo=sub, apply=True), removed=removed)
        self.assertEqual(code, 0)
        self.assertEqual(removed, [path])
        self.assertFalse(os.path.exists(path))

    def test_no_test_reaches_a_real_removal(self):
        self.assertIs(gccli.production_remove, _forbidden_remove)

    def test_real_production_remove_contained_to_temp_dir(self):
        root_real = worktrees.root(self.repo.path, ".worktrees/")
        os.makedirs(root_real, exist_ok=True)
        remove = _REAL_PRODUCTION_REMOVE(self.repo.path, root_real)
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        with self.assertRaises(gc.GcError):
            remove(outside)
        with self.assertRaises(gc.GcError):
            remove(root_real)
        self.assertTrue(os.path.isdir(outside))
        target = os.path.join(root_real, "gone")
        os.makedirs(target)
        with open(os.path.join(target, ".git"), "w", encoding="utf-8") as handle:
            handle.write("gitdir: /nonexistent/admin/worktrees/gone\n")
        remove(target)
        self.assertFalse(os.path.exists(target))

    def test_real_production_remove_handles_the_build_cache_root(self):
        wt_root = worktrees.root(self.repo.path, ".worktrees/")
        os.makedirs(wt_root, exist_ok=True)
        cache = tempfile.mkdtemp(prefix="korapy-gc-real-cache-")
        self.addCleanup(shutil.rmtree, cache, True)
        cache_root = os.path.join(cache, "builds")
        os.makedirs(cache_root)
        remove = _REAL_PRODUCTION_REMOVE(self.repo.path, wt_root, cache_root)
        target = os.path.join(cache_root, "build-1102-slug")
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "w", encoding="utf-8") as handle:
            handle.write("bytes\n")
        remove(target)
        self.assertFalse(os.path.exists(target))
        with self.assertRaises(gc.GcError):
            remove(cache_root)
        outside = tempfile.mkdtemp(prefix="korapy-gc-real-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        with self.assertRaises(gc.GcError):
            remove(outside)
        link = os.path.join(cache_root, "build-1103-other")
        os.symlink(outside, link)
        with self.assertRaises(gc.GcError):
            remove(link)
        self.assertTrue(os.path.islink(link))
        self.assertTrue(os.path.isdir(outside))

    def test_candidate_equal_to_root_is_kept(self):
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        row = gc.DanglingRow(plan.root, True, "pretend planned")
        with mock.patch.object(gc, "plan", return_value=dataclasses.replace(plan, dangling=[row])):
            removed = []
            _, result = gc.apply(
                self.repo.path,
                base=BASE,
                pr_index={},
                root=".worktrees/",
                remove=removed.append,
            )
        self.assertEqual(removed, [])
        kept = dict(result.kept)
        self.assertIn(plan.root, kept)
        self.assertIn("escapes", kept[plan.root])

    def _standalone(self, name="solo"):
        """A standalone checkout under the worktree root, unknown to git."""
        path = os.path.join(self.repo.worktrees_root(), name)
        os.makedirs(path, exist_ok=True)
        for args in (
            ("init", "-q", "-b", BASE),
            ("config", "user.name", "t"),
            ("config", "user.email", "t@t"),
        ):
            proc = self.repo.git(*args, cwd=path)
            assert proc.returncode == 0, proc.stderr
        with open(os.path.join(path, "solo.txt"), "w", encoding="utf-8") as handle:
            handle.write("solo\n")
        self.assertEqual(self.repo.git("add", "-A", cwd=path).returncode, 0)
        self.assertEqual(self.repo.git("commit", "-q", "-m", "solo base", cwd=path).returncode, 0)
        return path

    def test_standalone_checkout_with_unique_branch_is_kept(self):
        path = self._standalone()
        self.repo.git("checkout", "-q", "-b", "unique-work", cwd=path)
        with open(os.path.join(path, "unique.txt"), "w", encoding="utf-8") as handle:
            handle.write("unique\n")
        self.repo.git("add", "-A", cwd=path)
        self.repo.git("commit", "-q", "-m", "unique work", cwd=path)
        self.repo.git("checkout", "-q", BASE, cwd=path)
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        rows = {d.path: d for d in plan.dangling}
        self.assertIn(path, rows)
        self.assertFalse(rows[path].planned)
        self.assertIn("outside the base", rows[path].reason)
        removed = []
        gc.apply(self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=removed.append)
        self.assertEqual(removed, [])
        proc = self.repo.git("rev-parse", "--verify", "-q", "unique-work", cwd=path)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_standalone_checkout_with_stash_is_kept(self):
        path = self._standalone()
        with open(os.path.join(path, "solo.txt"), "a", encoding="utf-8") as handle:
            handle.write("more\n")
        proc = self.repo.git("stash", "push", "-q", "-m", "wink", cwd=path)
        assert proc.returncode == 0, proc.stderr
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        rows = {d.path: d for d in plan.dangling}
        self.assertIn(path, rows)
        self.assertFalse(rows[path].planned)
        self.assertIn("stash", rows[path].reason)
        removed = []
        gc.apply(self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=removed.append)
        proc = self.repo.git("stash", "list", cwd=path)
        self.assertIn("wink", proc.stdout)

    def test_standalone_clean_checkout_is_still_planned(self):
        path = self._standalone()
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        rows = {d.path: d for d in plan.dangling}
        self.assertTrue(rows[path].planned)
        removed = []
        _, result = gc.apply(
            self.repo.path, base=BASE, pr_index={}, root=".worktrees/", remove=removed.append
        )
        self.assertEqual(removed, [path])
        self.assertIn(path, result.removed)
        for entry in removed:
            shutil.rmtree(entry, ignore_errors=True)
        self.assertFalse(os.path.exists(path))

    def test_bad_settings_is_usage_error(self):
        with mock.patch.object(
            gccli.settings, "load", side_effect=gccli.settings.SettingsError("bad config")
        ):
            with mock.patch.object(gccli.settings, "find_root", return_value=None):
                code = gccli.cmd_gc(self._args())
        self.assertEqual(code, 4)

    def test_superseded_worktree_is_not_planned(self):
        self.repo.checkout("sq-wt", new=True)
        self.repo.write("sq-wt.txt", "sq\n")
        self.repo.git("add", "-A")
        self.repo.commit("add widget for worktree")
        self.repo.checkout(BASE)
        self.assertEqual(self.repo.git("merge", "--squash", "sq-wt").returncode, 0)
        self.assertEqual(
            self.repo.git(
                "commit", "-q", "-m", "add widget for worktree", "-m", "squashed"
            ).returncode,
            0,
        )
        os.makedirs(self.repo.worktrees_root(), exist_ok=True)
        proc = self.repo.git(
            "worktree", "add", os.path.join(self.repo.path, ".worktrees", "sq"), "sq-wt"
        )
        assert proc.returncode == 0, proc.stderr
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        rows = {os.path.basename(r.path): r for r in plan.registered}
        self.assertFalse(rows["sq"].planned)
        self.assertIn("superseded", rows["sq"].reason)
        self.assertFalse(any(r.planned for r in plan.registered))

    def test_hostile_branch_name_is_quoted(self):
        name = "evil$(touch-pwned)"
        self.repo.checkout(name, new=True)
        self.repo.write("evil.txt", "evil\n")
        self.repo.git("add", "-A")
        self.repo.commit("evil work")
        self.repo.checkout(BASE)
        self.repo.git("merge", "-q", name)
        plan = gc.plan(self.repo.path, base=BASE, pr_index={}, root=".worktrees/")
        quoted = shlex.quote(name)
        self.assertIn(f"git branch -d {quoted}", gc.format_plan(plan))
        body = json.loads(gccli.plan_json(plan))
        cmds = {b["name"]: b["delete_command"] for b in body["branches"]}
        self.assertEqual(cmds[name], f"git branch -d {quoted}")

    # -- hygiene-managed roots -------------------------------------------------

    def test_dangling_path_under_a_managed_root_is_kept(self):
        path = self._dangling()
        plan = gc.plan(
            self.repo.path,
            base=BASE,
            pr_index={},
            root=".worktrees/",
            managed=(os.path.realpath(path),),
        )
        rows = {d.path: d for d in plan.dangling}
        self.assertIn(path, rows)
        self.assertFalse(rows[path].planned)
        self.assertIn("hygiene-managed", rows[path].reason)

    def test_managed_parent_keeps_every_dangling_path_below_it(self):
        self._dangling()
        plan = gc.plan(
            self.repo.path,
            base=BASE,
            pr_index={},
            root=".worktrees/",
            managed=(os.path.realpath(self.repo.worktrees_root()),),
        )
        self.assertTrue(plan.dangling)
        for row in plan.dangling:
            self.assertFalse(row.planned)

    def test_registered_worktree_under_a_managed_root_is_kept(self):
        self._land("wt-managed")
        path = self._add_worktree("m-wt", "on-managed")
        plan = gc.plan(
            self.repo.path,
            base=BASE,
            pr_index={"on-managed": "merged"},
            root=".worktrees/",
            managed=(os.path.realpath(path),),
        )
        rows = {os.path.basename(r.path): r for r in plan.registered}
        self.assertFalse(rows["m-wt"].planned)
        self.assertIn("hygiene-managed", rows["m-wt"].reason)

    def test_apply_keeps_its_hands_off_a_managed_path(self):
        path = self._dangling()
        removed = []
        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={},
            root=".worktrees/",
            remove=removed.append,
            managed=(os.path.realpath(path),),
        )
        self.assertEqual(removed, [])
        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.isdir(path))

    def test_bad_hygiene_rule_refuses_through_the_verb(self):
        from korapy import settings

        with mock.patch.object(
            gccli.hygiene, "rules", side_effect=settings.SettingsError("bad hygiene")
        ):
            code, _out = self._run_gc(self._args())
        self.assertEqual(code, 4)

    def test_managed_paths_are_kept_through_the_verb(self):
        path = self._dangling()
        with mock.patch.object(gccli.hygiene, "rules", return_value={}):
            with mock.patch.object(
                gccli.hygiene,
                "declared_roots",
                return_value={"x": os.path.realpath(path)},
            ):
                code, out = self._run_gc(self._args())
        self.assertEqual(code, 1)
        self.assertIn("hygiene-managed", out)


class UnreadableGitTest(unittest.TestCase):
    """A git read that fails or loses bytes proves nothing: nothing is removed."""

    def setUp(self):
        _scrub_git_env(self)
        self.repo = Repo(self)
        self.removed = []

    def add_worktree(self, dirname, branch):
        path = os.path.join(os.fsencode(self.repo.worktrees_root()), dirname)
        proc = self.repo.git("worktree", "add", "-q", "-b", branch, path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return os.fsdecode(path)

    def apply(self, run=gc.git, pr_index=None):
        return gc.apply(
            self.repo.path,
            pr_index=pr_index or {},
            root=".worktrees/",
            base=BASE,
            remove=self.removed.append,
            run=run,
        )

    def failing(self, broken, skip=0):
        """The real git, but `broken(args)` calls after the first `skip` raise."""
        seen = []

        def run(args, cwd):
            if broken(args):
                seen.append(args)
                if len(seen) > skip:
                    raise gc.GcError("git timed out")
            return gc.git(args, cwd)

        return run

    def test_no_failing_read_lets_a_removal_through(self):
        path = self.add_worktree(b"5-a", "feat/5-a")
        reads = ("rev-parse", "branch", "merge-base", "worktree", "status", "rev-list")
        for verb in reads:
            with self.subTest(read=verb):
                with self.assertRaises(gc.GcError):
                    self.apply(self.failing(lambda args, verb=verb: args[0] == verb))
                self.assertEqual(self.removed, [])
        self.apply()
        self.assertEqual(self.removed, [path])

    def test_a_read_failing_at_the_recheck_keeps_that_row_only(self):
        self.add_worktree(b"5-a", "feat/5-a")
        self.add_worktree(b"6-b", "feat/6-b")
        dangling = os.path.join(self.repo.worktrees_root(), "junk")
        self.repo.git("clone", "-q", self.repo.path, dangling)
        _, clean = self.apply()
        self.assertEqual(len(clean.removed), 3)
        # Three plan-time status reads pass, then every recheck fails.
        self.removed.clear()
        run = self.failing(lambda args: args[0] == "status", skip=3)
        _, result = self.apply(run)
        self.assertEqual(self.removed, [])
        self.assertEqual({reason for _, reason in result.kept}, {"git timed out"})
        self.assertEqual(len(result.kept), 3)

    def test_a_failing_prune_is_reported_not_raised(self):
        path = self.add_worktree(b"5-a", "feat/5-a")
        shutil.rmtree(path)
        run = self.failing(lambda args: args == ["worktree", "prune"])
        _, result = self.apply(run)
        self.assertEqual((result.pruned, result.prune_error), (False, "git timed out"))
        plan, result = self.apply()
        self.assertEqual((result.pruned, self.removed), (True, []))
        self.assertEqual(plan.registered[-1].reason, "its directory is gone")

    def test_an_unreadable_current_branch_is_not_no_current_branch(self):
        def run(args, cwd):
            if args == ["branch", "--show-current"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: broken")
            return gc.git(args, cwd)

        with self.assertRaisesRegex(gc.GcError, "fatal: broken"):
            self.repo.categories(run=run)

    def test_an_undecodable_branch_name_is_never_offered_for_deletion(self):
        proc = self.repo.git("branch", b"feat/5-caf\xe9")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        shown = "feat/5-caf\ufffd"
        plan, _ = self.apply(pr_index={shown: "merged"})
        self.assertEqual([(a.branch.name, a.category) for a in plan.audits], [(shown, gc.UNKNOWN)])
        self.assertNotIn("git branch -d", gc.format_plan(plan))
        self.assertIsNone(gc.plan_dict(plan)["branches"][0]["delete_command"])

    def test_a_separator_in_a_branch_name_never_makes_another_name(self):
        name = "feat/5-a\u2028b"
        self.assertEqual(self.repo.git("branch", name).returncode, 0)
        self.assertEqual(self.repo.categories(), {name: gc.LANDED})

    def test_subjects_that_only_match_after_replacement_prove_nothing(self):
        def run(args, cwd):
            proc = gc.git(args, cwd)
            if args[:2] == ["branch", "--format"]:
                proc.stdout = "sq\t" + "0" * 40 + "\tadd caf\ufffd\t\t\n"
            elif args[0] == "log":
                proc.stdout = "add caf\ufffd\n"
            return proc

        self.assertEqual(self.repo.categories(run=run), {"sq": gc.NO_UPSTREAM})

    def test_a_worktree_on_an_undecodable_branch_is_kept(self):
        self.add_worktree(b"5-a", b"feat/5-caf\xe9")
        plan, _ = self.apply(pr_index={"feat/5-caf\ufffd": "merged"})
        self.assertEqual(self.removed, [])
        self.assertIn("not valid UTF-8", plan.registered[-1].reason)

    def test_a_registered_worktree_at_an_undecodable_path_is_kept(self):
        self.add_worktree(b"5-caf\xe9", "feat/5-a")
        # The directory the replaced name would point at is another one.
        decoy = os.path.join(self.repo.worktrees_root(), "5-caf\ufffd")
        os.makedirs(decoy)
        plan, _ = self.apply()
        self.assertEqual(self.removed, [])
        self.assertIn("not valid UTF-8", plan.registered[-1].reason)
        self.assertFalse(any(row.planned for row in plan.dangling))
        gc.format_plan(plan).encode("utf-8")

    def test_a_link_to_an_undecodable_worktree_is_kept(self):
        path = self.add_worktree(b"5-caf\xe9", "feat/5-a")
        os.symlink(path, os.path.join(self.repo.worktrees_root(), "link"))
        self.apply()
        self.assertEqual(self.removed, [])

    def test_an_undecodable_escape_is_refused_and_printable(self):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        root = self.repo.worktrees_root()
        os.makedirs(root)
        os.symlink(os.fsencode(outside.name), os.path.join(os.fsencode(root), b"caf\xe9"))
        plan, _ = self.apply()
        self.assertEqual(plan.refused, [os.path.join(root, "caf\ufffd")])
        self.assertEqual(self.removed, [])

    def test_an_undecodable_clone_path_is_refused(self):
        with stub_git(lambda args: b"/w/caf\xe9\n"):
            with self.assertRaisesRegex(gc.GcError, "not valid UTF-8"):
                gc.clone_root("/w", gc.git)

    def ignore_worktrees(self):
        self.repo.write(".gitignore", ".worktrees/\n")
        self.repo.git("add", "-A")
        self.repo.commit("ignore worktrees")

    def write_notes(self, name="notes"):
        path = os.path.join(self.repo.worktrees_root(), name)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "precious.txt"), "w", encoding="utf-8") as handle:
            handle.write("only copy\n")
        return path

    def test_a_plain_directory_is_not_judged_by_the_clone_around_it(self):
        self.ignore_worktrees()
        path = self.write_notes()
        clone = os.path.join(self.repo.worktrees_root(), "clone")
        self.repo.git("clone", "-q", self.repo.path, clone)
        plan, _ = self.apply()
        self.assertEqual(self.removed, [clone])
        reasons = {row.path: row.reason for row in plan.dangling}
        self.assertIn("not a checkout of its own", reasons[path])

    def test_a_registered_worktree_that_lost_its_git_file_is_kept(self):
        self.ignore_worktrees()
        path = self.add_worktree(b"5-a", "feat/5-a")
        os.remove(os.path.join(path, ".git"))
        self.write_notes("5-a")
        plan, _ = self.apply()
        self.assertEqual(self.removed, [])
        self.assertIn("not a checkout of its own", plan.registered[-1].reason)

    def test_a_checkout_root_git_cannot_name_is_kept(self):
        path = os.path.join(self.repo.worktrees_root(), "clone")
        self.repo.git("clone", "-q", self.repo.path, path)

        for code, out in ((128, ""), (0, path + "\ufffd\n"), (0, "")):

            def run(args, cwd, code=code, out=out):
                if args == ["rev-parse", "--show-toplevel"] and cwd == path:
                    return subprocess.CompletedProcess(args, code, out, "fatal: broken")
                return gc.git(args, cwd)

            with self.subTest(code=code, out=ascii(out)):
                self.apply(run)
                self.assertEqual(self.removed, [])

    def test_a_line_break_in_a_worktree_path_refuses_the_listing(self):
        self.repo.git("commit", "-q", "--allow-empty", "-m", "ahead")
        self.add_worktree(b"5-a", "feat/5-a")
        for name in (b"5-a\nb", b"5-a\rb", b"5-a\n", b"5-a\ndetached"):
            with self.subTest(name=name):
                path = self.add_worktree(name, "feat/6-b")
                with self.assertRaisesRegex(gc.GcError, "cannot list worktrees"):
                    self.apply()
                self.assertEqual(self.removed, [])
                self.repo.git("worktree", "remove", "--force", path)
                self.repo.git("branch", "-D", "feat/6-b")

    def test_a_failed_or_empty_worktree_listing_exits_3_and_removes_nothing(self):
        self.add_worktree(b"5-a", "feat/5-a")
        for code in (0, 128):

            def run(args, cwd, code=code):
                if args[:2] == ["worktree", "list"]:
                    return subprocess.CompletedProcess(args, code, "", "fatal: broken")
                return _REAL_GIT(args, cwd)

            err = io.StringIO()
            args = argparse.Namespace(repo=self.repo.path, apply=True, json=False)
            remover = lambda *roots: self.removed.append
            with (
                self.subTest(code=code),
                mock.patch.object(gccli, "production_remove", remover),
                mock.patch.object(gc.gitrun, "run_or_raise", lambda a, c, e, timeout: run(a, c)),
                redirect_stderr(err),
            ):
                self.assertEqual(gccli.cmd_gc(args), 3)
                self.assertEqual(self.removed, [])
                self.assertIn("cannot list worktrees", err.getvalue())

    def test_an_undecodable_git_pointer_keeps_the_row_and_continues(self):
        for name, content in (("bad", b"gitdir: /gone/caf\xe9\n"), ("good", b"gitdir: /gone/x\n")):
            path = os.path.join(self.repo.worktrees_root(), name)
            os.makedirs(path)
            with open(os.path.join(path, ".git"), "wb") as handle:
                handle.write(content)
        plan, _ = self.apply()
        self.assertEqual(self.removed, [path])
        self.assertIn("not valid UTF-8", plan.dangling[0].reason)

    def test_the_verb_exits_3_on_one_line_when_git_cannot_run(self):
        for failure in (FileNotFoundError(2, "No such file"), subprocess.TimeoutExpired("git", 9)):
            for apply in (False, True):
                err = io.StringIO()
                args = argparse.Namespace(repo=self.repo.path, apply=apply, json=False)
                with stub_git(lambda args, failure=failure: failure), redirect_stderr(err):
                    self.assertEqual(gccli.cmd_gc(args), 3)
                self.assertRegex(err.getvalue(), r"\Akorapy gc: git rev-parse in [^\n]*\n\Z")


class ProductionForgePriorityTest(unittest.TestCase):
    """The gc forge draws the agent share.

    The reads are productive, so one public forge call into a
    recording bucket asserts ``AGENT_PRIORITY`` reaches ``acquire``.
    """

    def test_production_forge_draws_the_agent_share(self):
        from korapy import gccli
        from korapy.github import gh

        priorities = []

        class RecordingPacer:
            def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
                priorities.append(priority)

            def cooldown(self, seconds):
                return None

        pacer = RecordingPacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            with mock.patch.object(gh, "run", return_value="{}"):
                with mock.patch.object(gh, "_default_budget_s", return_value=0):
                    self.assertTrue(gccli._production_forge().repo_exists("acme/app"))
        self.assertEqual(priorities, [gh.AGENT_PRIORITY])


class BuildCacheTest(unittest.TestCase):
    """A merged ticket's per-worktree build cache is reclaimed by gc.

    Fake filesystem only: a real temp git repo plus real temp cache
    dirs under a temp root (local only, nothing outside the temp
    dirs). Covers a merged ticket (planned and removed with its size
    reported), a running ticket (kept for its live unit), an
    unremovable cache (kept and named, nothing raised), and two
    caches keying on one ticket number where only the merged
    worktree's cache goes.
    """

    def setUp(self):
        _scrub_git_env(self)
        self.repo = Repo(self)
        tmp = tempfile.mkdtemp(prefix="korapy-gc-cache-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.build_root = os.path.join(tmp, "builds")
        os.makedirs(self.build_root)

    def _branch(self, branch, subject="work"):
        self.repo.checkout(branch, new=True)
        self.repo.write(f"{subject}.txt", f"{subject}\n")
        self.repo.git("add", "-A")
        self.repo.commit(subject)
        self.repo.checkout(BASE)

    def _cache(self, name, size=2048):
        path = os.path.join(self.build_root, name)
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "out.bin"), "wb") as handle:
            handle.write(b"z" * size)
        return path

    def _plan(self, pr_index, live):
        return gc.plan(
            self.repo.path,
            base=BASE,
            pr_index=pr_index,
            root=".worktrees/",
            build_cache_root=self.build_root,
            repo_name="acme",
            live=live,
        )

    def test_merged_ticket_cache_is_planned_with_its_size(self):
        self._branch("fix/1102-slug", subject="merged work")
        target = self._cache("build-1102-slug", size=2048)
        plan = self._plan({"fix/1102-slug": "merged"}, set())
        rows = {c.path: c for c in plan.caches}
        self.assertIn(target, rows)
        self.assertTrue(rows[target].planned)
        self.assertEqual(rows[target].bytes, 2048)
        self.assertIn("1102", rows[target].ticket)
        self.assertTrue(gc.actionable(plan))
        self.assertIn("build-1102-slug", gc.format_plan(plan))
        self.assertIn("2048", gc.format_plan(plan))

    def test_running_ticket_cache_is_kept_for_its_live_unit(self):
        self._branch("fix/1103-other", subject="running work")
        target = self._cache("build-1103-other", size=1024)
        plan = self._plan({"fix/1103-other": "merged"}, {("acme", 1103)})
        rows = {c.path: c for c in plan.caches}
        self.assertIn(target, rows)
        self.assertFalse(rows[target].planned)
        self.assertIn("live unit", rows[target].reason)
        removed = []
        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1103-other": "merged"},
            root=".worktrees/",
            remove=removed.append,
            build_cache_root=self.build_root,
            repo_name="acme",
            live={("acme", 1103)},
        )
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isdir(target))
        self.assertEqual(result.removed, [])
        self.assertIn("live unit", gc.format_plan(plan))

    def test_unremovable_cache_is_kept_and_named(self):
        self._branch("fix/1104-stuck", subject="stuck work")
        target = self._cache("build-1104-stuck", size=512)

        def refusing(path):
            raise OSError("owned by another user")

        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1104-stuck": "merged"},
            root=".worktrees/",
            remove=refusing,
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
        )
        kept = dict(result.kept)
        self.assertIn(target, kept)
        self.assertIn("another user", kept[target])
        self.assertTrue(os.path.isdir(target))

    def test_two_caches_for_one_ticket_only_the_merged_one_goes(self):
        self._branch("fix/1105-a", subject="merged a")
        self._branch("fix/1105-b", subject="open b")
        gone = self._cache("build-1105-a", size=256)
        stays = self._cache("build-1105-b", size=256)
        preview = self._plan({"fix/1105-a": "merged"}, set())
        by_path = {c.path: c for c in preview.caches}
        self.assertTrue(by_path[gone].planned)
        self.assertFalse(by_path[stays].planned)
        self.assertIn("no merge proof", by_path[stays].reason)
        removed = []
        plan, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1105-a": "merged"},
            root=".worktrees/",
            remove=lambda path: (removed.append(path), shutil.rmtree(path)),
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
        )
        self.assertIn(gone, removed)
        self.assertNotIn(stays, removed)
        self.assertTrue(os.path.isdir(stays))
        self.assertFalse(os.path.exists(gone))

    def test_file_shaped_cache_is_kept_as_not_a_directory(self):
        self._branch("fix/1106-f", subject="file work")
        target = os.path.join(self.build_root, "build-1106-f")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("flat\n")
        plan = self._plan({"fix/1106-f": "merged"}, set())
        rows = {c.path: c for c in plan.caches}
        self.assertIn(target, rows)
        self.assertFalse(rows[target].planned)
        self.assertIn("not a directory", rows[target].reason)

    def test_symlink_cache_is_kept(self):
        self._branch("fix/1107-s", subject="link work")
        real = self._cache("real-1107", size=128)
        link = os.path.join(self.build_root, "build-1107-s")
        os.symlink(real, link)
        plan = self._plan({"fix/1107-s": "merged"}, set())
        rows = {c.path: c for c in plan.caches}
        self.assertIn(link, rows)
        self.assertFalse(rows[link].planned)
        self.assertIn("symlink", rows[link].reason)

    def test_escaping_symlink_is_refused(self):
        self._branch("fix/1108-e", subject="escape work")
        outside = tempfile.mkdtemp(prefix="korapy-gc-cache-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        link = os.path.join(self.build_root, "build-1108-e")
        os.symlink(outside, link)
        plan = self._plan({"fix/1108-e": "merged"}, set())
        self.assertIn(link, plan.refused)
        self.assertNotIn(link, {c.path for c in plan.caches})
        self.assertTrue(os.path.isdir(outside))

    def test_hygiene_managed_cache_is_kept(self):
        self._branch("fix/1109-h", subject="managed work")
        target = self._cache("build-1109-h", size=64)
        plan = gc.plan(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1109-h": "merged"},
            root=".worktrees/",
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
            managed=(os.path.realpath(self.build_root),),
        )
        rows = {c.path: c for c in plan.caches}
        self.assertIn(target, rows)
        self.assertFalse(rows[target].planned)
        self.assertIn("hygiene-managed", rows[target].reason)

    def test_unreadable_live_listing_keeps_everything(self):
        self._branch("fix/1110-u", subject="unknown live work")
        target = self._cache("build-1110-u", size=64)
        plan = self._plan({"fix/1110-u": "merged"}, None)
        rows = {c.path: c for c in plan.caches}
        self.assertIn(target, rows)
        self.assertFalse(rows[target].planned)
        self.assertIn("live listing unreadable", rows[target].reason)

    def test_shared_names_stay_silent(self):
        self._branch("fix/1111-a", subject="shared work")
        target = self._cache("build-1111-a", size=64)
        shared = os.path.join(self.build_root, "scratch")
        os.makedirs(shared, exist_ok=True)
        stray = os.path.join(self.build_root, "build-notanumber")
        os.makedirs(stray, exist_ok=True)
        plan = self._plan({"fix/1111-a": "merged"}, set())
        paths = {c.path for c in plan.caches}
        self.assertIn(target, paths)
        self.assertNotIn(shared, paths)
        self.assertNotIn(stray, paths)

    def test_apply_relists_live_before_removal(self):
        self._branch("fix/1112-r", subject="relayed work")
        target = self._cache("build-1112-r", size=128)
        preview = self._plan({"fix/1112-r": "merged"}, set())
        self.assertTrue({c.path: c for c in preview.caches}[target].planned)
        removed = []
        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1112-r": "merged"},
            root=".worktrees/",
            remove=removed.append,
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
            live_source=lambda: {("acme", 1112)},
        )
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isdir(target))
        self.assertIn("live unit", dict(result.kept)[target])

    def test_apply_source_failure_keeps_everything(self):
        self._branch("fix/1113-w", subject="wobbly work")
        target = self._cache("build-1113-w", size=128)
        removed = []

        def failing():
            raise OSError("listing down")

        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1113-w": "merged"},
            root=".worktrees/",
            remove=removed.append,
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
            live_source=failing,
        )
        self.assertEqual(removed, [])
        self.assertTrue(os.path.isdir(target))
        self.assertIn(target, dict(result.kept))

    def test_apply_cache_vanished_between_plan_and_apply_is_kept(self):
        self._branch("fix/1115-v", subject="vanished work")
        target = self._cache("build-1115-v", size=128)
        preview = self._plan({"fix/1115-v": "merged"}, set())
        self.assertTrue({c.path: c for c in preview.caches}[target].planned)
        removed = []

        def vanishing_live():
            shutil.rmtree(target, ignore_errors=True)
            return set()

        _, result = gc.apply(
            self.repo.path,
            base=BASE,
            pr_index={"fix/1115-v": "merged"},
            root=".worktrees/",
            remove=removed.append,
            build_cache_root=self.build_root,
            repo_name="acme",
            live=set(),
            live_source=vanishing_live,
        )
        self.assertEqual(removed, [])
        kept = dict(result.kept)
        self.assertIn(target, kept)
        self.assertIn("no longer present", kept[target])

    def test_apply_report_names_bytes_for_removed_caches(self):
        self._branch("fix/1114-r", subject="report work")
        target = self._cache("build-1114-r", size=512)
        args = argparse.Namespace(repo=self.repo.path, json=False, apply=True)
        removed = []

        def fake_factory(repo, root_real, cache_root=None):
            def remove(path):
                removed.append(path)
                shutil.rmtree(path, ignore_errors=True)

            return remove

        out = io.StringIO()
        with redirect_stdout(out):
            with mock.patch.dict(os.environ, {"BASE_REF": BASE}):
                with mock.patch.object(
                    gccli.settings, "load", return_value={"git.worktrees": ".worktrees/"}
                ):
                    with mock.patch.object(
                        gccli.settings, "find_root", return_value=self.repo.path
                    ):
                        with mock.patch.object(
                            gccli.settings, "covering_repo", return_value="acme"
                        ):
                            with mock.patch.object(
                                gccli.paths,
                                "worktree_build_cache_root",
                                return_value=self.build_root,
                            ):
                                with mock.patch.object(
                                    gccli, "production_remove", new=fake_factory
                                ):
                                    with mock.patch.object(
                                        gccli,
                                        "live_pr_index",
                                        return_value=({"fix/1114-r": "merged"}, None),
                                    ):
                                        with mock.patch.object(
                                            gccli, "production_live", return_value=set()
                                        ):
                                            code = gccli.cmd_gc(args)
        self.assertEqual(code, 0)
        self.assertEqual(removed, [target])
        self.assertIn("512 bytes", out.getvalue())


class ProductionForgeCallerTest(unittest.TestCase):
    """The gc forge tags its calls `gc`.

    The `korapy gc` verb's forge reads must read apart from the drive
    loop's own reads in `gh-calls`, so the production runner threads
    the gc caller tag through the reset-wait retry.
    """

    def test_production_forge_tags_gc(self):
        from korapy.github import gh

        seen = {}

        def recording(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=recording):
            with mock.patch.object(gh, "_default_budget_s", return_value=0):
                self.assertTrue(gccli._production_forge().repo_exists("acme/app"))
        self.assertEqual(seen.get("caller"), "gc")


if __name__ == "__main__":
    unittest.main()
