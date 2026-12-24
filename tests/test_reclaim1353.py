"""Ticket 1353: one ordered reclaim sweep for merged tickets.

Worktrees of merged tickets are removed first with the `gc` proof,
then ticket-keyed directories, then images, so one sweep reaches the
images a just-removed worktree was pinning. Fakes only, but for one
temp repository: no docker, no network, no real state dirs.
"""

import dataclasses
import errno
import io
import os
import tempfile
import unittest

from korapy import doctor, drive, hygiene, launch, paths, prompts
from korapy import gc
from tests.test_reviewrecord import git_in


def finished_entry(repo, number):
    return {
        "id": f"agent-{repo}-{number}",
        "started_at": 100.0,
        "last_seen": 100.0,
        "ended_at": 50.0,
        "ticket": {"repo": repo, "number": number},
    }


def empty_listing():
    import argparse

    return argparse.Namespace(pairs=(), mains=(), notes=(), failed=False)


OPS_TOML = (
    '[[repo]]\nname = "acme"\nclone.path = "main"\n'
    "[hygiene.acme-builds]\n"
    'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
    'path = "builds"\nselector = "worktree"\n'
    'owner = "worktree"\ntemplate = "build-{worktree}"\n'
)

NOW = 1_700_000_000.0
HOUR = 3600


class ScratchPathTest(unittest.TestCase):
    def test_scratch_lives_under_the_repo_cache_dir(self):
        with tempfile.TemporaryDirectory(prefix="korapy-scratch-") as tmp:
            cache = os.path.join(tmp, "cache")
            env = {"KORAPY_CACHE": cache}
            found = paths.ticket_scratch_dir("acme", 1102, env=env)
            self.assertEqual(found, os.path.join(cache, "acme", "scratch", "1102"))

    def test_scratch_refuses_a_bad_repo_or_number(self):
        with tempfile.TemporaryDirectory(prefix="korapy-scratch-") as tmp:
            env = {"KORAPY_CACHE": os.path.join(tmp, "cache")}
            with self.assertRaises(paths.PathError):
                paths.ticket_scratch_dir("../evil", 1102, env=env)
            with self.assertRaises(paths.PathError):
                paths.ticket_scratch_dir("acme", 0, env=env)

    def test_scratch_template_matches_a_bare_ticket_number(self):
        self.assertTrue(
            hygiene.matches_ticket_template(
                {
                    "s": hygiene.Rule(
                        name="s",
                        repo="acme",
                        kind="dir",
                        base="cache",
                        path="acme/scratch",
                        selector="worktree",
                        owner="worktree",
                        template="{worktree}",
                        grace_hours=1,
                    )
                },
                "1102",
            )
        )


class ScratchLaunchTest(unittest.TestCase):
    def test_scratch_env_exports_the_temp_directory(self):
        env = launch.scratch_env("/cache/acme/scratch/1102")
        self.assertEqual(env["TMPDIR"], "/cache/acme/scratch/1102")
        self.assertEqual(env["TEMP"], "/cache/acme/scratch/1102")
        self.assertEqual(env["TMP"], "/cache/acme/scratch/1102")

    def test_ensure_scratch_creates_the_ticket_dir(self):
        with tempfile.TemporaryDirectory(prefix="korapy-scratch-") as tmp:
            env = {"KORAPY_CACHE": os.path.join(tmp, "cache")}
            found = launch.ensure_scratch_dir("acme", 1102, env=env)
            self.assertTrue(os.path.isdir(found))
            self.assertEqual(found, os.path.join(tmp, "cache", "acme", "scratch", "1102"))

    def test_prompts_allow_the_scratch_placeholder(self):
        self.assertIn("scratch", prompts.ALLOWED)

    def test_worker_and_reviewer_overrides_render_the_scratch_path(self):
        import types

        with tempfile.TemporaryDirectory(prefix="korapy-scratch-prompt-") as tmp:
            ops = os.path.join(tmp, "ops")
            os.makedirs(os.path.join(ops, ".korapy", "prompts"))
            for role in ("worker", "reviewer"):
                with open(
                    os.path.join(ops, ".korapy", "prompts", f"{role}.md"),
                    "w",
                    encoding="utf-8",
                ) as handle:
                    handle.write("work under {scratch} for {issue}\n")
            tgt = types.SimpleNamespace(
                repo="acme",
                clone=os.path.join(tmp, "clone"),
                resolved={"checks.test": "make test"},
            )
            expected = paths.ticket_scratch_dir("acme", 1102)
            worker_text = drive._worker_prompt(ops, tgt, 1102, "Add the thing")(
                "/tmp/wt", "feat/1102-slug"
            )
            self.assertIn(expected, worker_text)
            reviewer_text = drive._reviewer_prompt(ops, tgt, 1102, "Add the thing", "worker-1")(
                "/tmp/wt", "feat/1102-slug"
            )
            self.assertIn(expected, reviewer_text)


class RootOwnedTest(unittest.TestCase):
    def test_permission_failure_keeps_the_row_with_the_root_owned_reason(self):
        rule = hygiene.Rule(
            name="r",
            repo="acme",
            kind="dir",
            base="cache",
            path="builds",
            selector="worktree",
            owner="worktree",
            template="build-{worktree}",
            grace_hours=1,
        )
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            target = os.path.join(tmp, "build-1102-slug")
            os.makedirs(target)
            candidate = hygiene.Candidate(hygiene.HYGIENE_DIR, target, 6000, "safe", True)
            listing = [(rule, target)]
            _ = listing

            def scan(root):
                return [
                    hygiene.DirEntry(
                        path=target,
                        mtime=NOW - 9 * HOUR,
                        size=6000,
                        is_symlink=False,
                        realpath=target,
                    )
                ]

            def fail_remove(path):
                raise PermissionError(errno.EACCES, "Permission denied")

            result = hygiene.apply(
                [candidate],
                rules={"r": rule},
                roots={"r": tmp},
                now=NOW,
                scan=scan,
                entries=[finished_entry("acme", 1102)],
                live=set(),
                worktrees=[],
                mains=[],
                remove=fail_remove,
                remove_image=lambda image_id: None,
            )
            self.assertEqual(result.removed, [])
            [(kept_path, reason)] = result.kept
            self.assertEqual(kept_path, target)
            self.assertIn("root-owned files (6000 bytes)", reason)
            self.assertIn("invoking user", reason)

    def test_readonly_mount_keeps_the_row_with_the_remount_reason(self):
        rule = hygiene.Rule(
            name="r",
            repo="acme",
            kind="dir",
            base="cache",
            path="builds",
            selector="worktree",
            owner="worktree",
            template="build-{worktree}",
            grace_hours=1,
        )
        with tempfile.TemporaryDirectory(prefix="korapy-readonly-") as tmp:
            target = os.path.join(tmp, "build-1102-slug")
            os.makedirs(target)
            candidate = hygiene.Candidate(hygiene.HYGIENE_DIR, target, 6000, "safe", True)

            def scan(root):
                return [
                    hygiene.DirEntry(
                        path=target,
                        mtime=NOW - 9 * HOUR,
                        size=6000,
                        is_symlink=False,
                        realpath=target,
                    )
                ]

            def fail_remove(path):
                raise OSError(errno.EROFS, "Read-only file system")

            result = hygiene.apply(
                [candidate],
                rules={"r": rule},
                roots={"r": tmp},
                now=NOW,
                scan=scan,
                entries=[finished_entry("acme", 1102)],
                live=set(),
                worktrees=[],
                mains=[],
                remove=fail_remove,
                remove_image=lambda image_id: None,
            )
            self.assertEqual(result.removed, [])
            [(kept_path, reason)] = result.kept
            self.assertEqual(kept_path, target)
            self.assertIn("read-only filesystem (6000 bytes)", reason)
            self.assertNotIn("root-owned", reason)
            self.assertNotIn("invoking user", reason)

    def test_doctor_warns_naming_the_rule_and_the_project(self):
        rows = doctor.check_hygiene(
            None,
            [],
            (),
            root_owned=["rule acme-builds (project acme): /cache/acme/builds/build-9"],
        )
        self.assertEqual(len(rows), 1)
        [row] = rows
        self.assertEqual(row.status, "warn")
        self.assertIn("acme-builds", row.detail)
        self.assertIn("acme", row.detail)

    def test_find_root_owned_names_foreign_owned_entries(self):
        import argparse

        rules = {
            "acme-builds": hygiene.Rule(
                name="acme-builds",
                repo="acme",
                kind="dir",
                base="cache",
                path="builds",
                selector="worktree",
                owner="worktree",
                template="build-{worktree}",
                grace_hours=1,
            )
        }
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            target = os.path.join(tmp, "build-9")
            os.makedirs(target)

            def fake_stat(path):
                return argparse.Namespace(st_uid=0)

            found = hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=1000)
            self.assertEqual(found, [f"rule acme-builds (project acme): {target}"])
            self.assertEqual(
                hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=0),
                [],
            )

    def test_find_root_owned_flags_a_nested_foreign_owned_file(self):
        import argparse

        rules = {
            "acme-builds": hygiene.Rule(
                name="acme-builds",
                repo="acme",
                kind="dir",
                base="cache",
                path="builds",
                selector="worktree",
                owner="worktree",
                template="build-{worktree}",
                grace_hours=1,
            )
        }
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            target = os.path.join(tmp, "build-9")
            os.makedirs(target)
            nested = os.path.join(target, "LastTest.log")
            with open(nested, "w", encoding="utf-8") as handle:
                handle.write("root-owned log\n")

            def fake_stat(path):
                if path == target:
                    return argparse.Namespace(st_uid=1000)
                return argparse.Namespace(st_uid=0)

            found = hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=1000)
            self.assertEqual(found, [f"rule acme-builds (project acme): {nested}"])

    def test_find_root_owned_skips_a_symlink_to_an_outside_dir(self):
        import argparse

        rules = {
            "acme-builds": hygiene.Rule(
                name="acme-builds",
                repo="acme",
                kind="dir",
                base="cache",
                path="builds",
                selector="worktree",
                owner="worktree",
                template="build-{worktree}",
                grace_hours=1,
            )
        }
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            with tempfile.TemporaryDirectory(prefix="korapy-outside-") as outer:
                target = os.path.join(tmp, "build-9")
                os.makedirs(target)
                link = os.path.join(target, "toolchains")
                os.symlink(outer, link)

                def fake_stat(path):
                    if path == target:
                        return argparse.Namespace(st_uid=1000)
                    return argparse.Namespace(st_uid=0)

                self.assertEqual(
                    hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=1000),
                    [],
                )

    def test_find_root_owned_skips_a_foreign_owned_symlink_under_a_writable_root(self):
        import argparse

        rules = {
            "acme-builds": hygiene.Rule(
                name="acme-builds",
                repo="acme",
                kind="dir",
                base="cache",
                path="builds",
                selector="worktree",
                owner="worktree",
                template="build-{worktree}",
                grace_hours=1,
            )
        }
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            with tempfile.TemporaryDirectory(prefix="korapy-outside-") as outer:
                link = os.path.join(tmp, "linked-build")
                os.symlink(outer, link)

                def fake_stat(path):
                    return argparse.Namespace(st_uid=0)

                self.assertEqual(
                    hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=1000),
                    [],
                )

    def test_find_root_owned_ignores_a_foreign_owned_file_under_a_writable_root(self):
        import argparse

        rules = {
            "acme-builds": hygiene.Rule(
                name="acme-builds",
                repo="acme",
                kind="dir",
                base="cache",
                path="builds",
                selector="worktree",
                owner="worktree",
                template="build-{worktree}",
                grace_hours=1,
            )
        }
        with tempfile.TemporaryDirectory(prefix="korapy-rootowned-") as tmp:
            stray = os.path.join(tmp, "stray.log")
            with open(stray, "w", encoding="utf-8") as handle:
                handle.write("unlinks with the parent write bit\n")

            def fake_stat(path):
                return argparse.Namespace(st_uid=0)

            self.assertEqual(
                hygiene.find_root_owned(rules, {"acme-builds": tmp}, stat=fake_stat, euid=1000),
                [],
            )


class WorktreeSweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-1353-")
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "cache")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.cache)
        os.makedirs(self.state)
        self.env = {"KORAPY_CACHE": self.cache, "KORAPY_STATE": self.state}

    def write_ops(self, text=OPS_TOML):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        os.makedirs(os.path.join(ops, "main"), exist_ok=True)
        return ops

    def sweep(
        self,
        ops,
        *,
        gc_plan=None,
        pr_index_fn=None,
        git_run=None,
        scan_rows=(),
        images=(),
        live=frozenset(),
        max_paths=25,
        entries=None,
        entries_fn=None,
        live_fn=None,
    ):
        removed = []

        def make_remove(roots):
            def remove(path):
                removed.append(path)

            return remove

        outcome = drive.reclaim_sweep(
            [ops],
            now=NOW,
            max_paths=max_paths,
            make_remove=make_remove,
            remove_image=removed.append,
            scan=lambda root: list(scan_rows),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: set(),
            entries=[finished_entry("acme", 1102)] if entries is None else entries,
            live=None if live is None else set(live),
            entries_fn=entries_fn,
            live_fn=live_fn,
            list_worktrees=lambda root, setting: empty_listing(),
            worktrees_setting=".worktrees/",
            env=self.env,
            gc_plan=gc_plan,
            pr_index_fn=pr_index_fn,
            git_run=git_run,
        )
        return outcome, removed

    def wt_path(self, ops):
        path = os.path.join(ops, "main", ".worktrees", "1102-slug")
        os.makedirs(path, exist_ok=True)
        return path

    def merged_plan(self, path):
        return gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="feat/1102-slug",
                    category=gc.MERGED_PR,
                    planned=True,
                    reason="branch merged-pr, clean",
                )
            ],
        )

    def test_merged_worktree_is_removed_with_the_gc_proof(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertTrue(outcome.swept)
        self.assertIn(path, removed)

    def test_a_plain_directory_survives_the_sweep_with_the_real_plan(self):
        ops = self.write_ops()
        main = os.path.join(ops, "main")
        git_in(main, "init", "-q", "-b", "master")
        with open(os.path.join(main, ".gitignore"), "w", encoding="utf-8") as handle:
            handle.write(".worktrees/\n")
        git_in(main, "add", "-A")
        git_in(main, "commit", "-q", "-m", "base")
        # The default base is a remote-tracking ref.
        git_in(main, "update-ref", "refs/remotes/origin/master", "HEAD")
        root = os.path.join(main, ".worktrees")
        notes, stale = os.path.join(root, "notes"), os.path.join(root, "stale")
        for path, name, text in (
            (notes, "precious.txt", "only copy\n"),
            (stale, ".git", "gitdir: /nonexistent/admin\n"),
        ):
            os.makedirs(path)
            with open(os.path.join(path, name), "w", encoding="utf-8") as handle:
                handle.write(text)
        outcome, removed = self.sweep(
            ops, gc_plan=gc.plan, pr_index_fn=lambda clone: ({}, None), git_run=gc.git
        )
        self.assertEqual(removed, [os.path.realpath(stale)])
        self.assertIn(os.path.realpath(notes), [path for path, _reason in outcome.kept])

    def test_dirty_worktree_is_kept_with_its_reason(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="feat/1102-slug",
                    category=gc.MERGED_PR,
                    planned=False,
                    reason="tree is dirty",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertEqual(removed, [])
        self.assertIn((path, "tree is dirty"), outcome.kept)

    def test_live_unit_holds_the_merged_worktree(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
            live=frozenset({("acme", 1102)}),
        )
        self.assertEqual(removed, [])
        self.assertTrue(any(path == kept for kept, _reason in outcome.kept))

    def two_worktree_sweep(self, **readers):
        """Two merged worktrees (1102, 1103) planned safe, then re-checked."""
        ops = self.write_ops()
        first = self.wt_path(ops)
        second = os.path.join(os.path.dirname(first), "1103-slug")
        os.makedirs(second)
        plan = self.merged_plan(first)
        plan.registered.extend(
            dataclasses.replace(row, path=second, branch="feat/1103-slug")
            for row in list(plan.registered)
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({}, None),
            git_run=lambda args, cwd: None,
            **readers,
        )
        self.assertTrue(outcome.swept)
        return outcome, removed, first, second

    def open_entry(self, agent, started_at):
        return {
            "id": agent,
            "started_at": started_at,
            "last_seen": NOW,
            "ticket": {"repo": "acme", "number": 1102},
        }

    def test_unit_started_since_the_plan_keeps_only_its_worktree(self):
        outcome, removed, first, second = self.two_worktree_sweep(live_fn=lambda: {("acme", 1102)})
        self.assertEqual(removed, [second])
        self.assertEqual(outcome.kept, [(first, "a live unit holds ticket acme-1102")])

    def test_units_started_on_both_tickets_keep_both_worktrees(self):
        outcome, removed, first, second = self.two_worktree_sweep(
            live_fn=lambda: {("acme", 1102), ("acme", 1103)}
        )
        self.assertEqual(removed, [])
        self.assertEqual({path for path, _reason in outcome.kept}, {first, second})

    def test_entry_opened_since_the_plan_keeps_only_its_worktree(self):
        outcome, removed, first, second = self.two_worktree_sweep(
            entries_fn=lambda: [
                finished_entry("acme", 1102),
                self.open_entry("agent-new", NOW - 1),
            ]
        )
        self.assertEqual(removed, [second])
        self.assertEqual(outcome.kept, [(first, "an agent opened ticket acme-1102 since the plan")])

    def test_second_agent_on_an_already_open_ticket_keeps_the_worktree(self):
        old = self.open_entry("agent-old", NOW - 500)
        _outcome, removed, _first, second = self.two_worktree_sweep(
            entries=[old],
            entries_fn=lambda: [old, self.open_entry("agent-new", NOW - 1)],
        )
        self.assertEqual(removed, [second])

    def test_open_entry_moving_to_a_ticket_since_the_plan_keeps_its_worktree(self):
        moved = self.open_entry("agent-hook", NOW - 500)
        for before in (None, {"repo": "acme", "number": 7}):
            with self.subTest(before=before):
                self.setUp()
                outcome, removed, first, second = self.two_worktree_sweep(
                    entries=[{**moved, "ticket": before}], entries_fn=lambda: [moved]
                )
                self.assertEqual(removed, [second])
                self.assertIn(
                    (first, "an agent opened ticket acme-1102 since the plan"), outcome.kept
                )

    def shared_clone_sweep(self, live):
        """One merged worktree under two repo entries that share a clone."""
        ops = self.write_ops('[[repo]]\nname = "other"\nclone.path = "main"\n' + OPS_TOML)
        path = self.wt_path(ops)
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({}, None),
            git_run=lambda args, cwd: None,
            live=live,
        )
        return outcome, removed, path

    def test_live_unit_under_either_entry_of_a_shared_clone_keeps_the_worktree(self):
        for name in ("acme", "other"):
            with self.subTest(name=name):
                self.setUp()
                outcome, removed, path = self.shared_clone_sweep({(name, 1102)})
                self.assertEqual(removed, [])
                self.assertIn((path, f"a live unit holds ticket {name}-1102"), outcome.kept)

    def test_shared_clone_worktree_removable_under_both_entries_is_removed(self):
        _outcome, removed, path = self.shared_clone_sweep(set())
        self.assertEqual(set(removed), {path})

    def test_entry_already_open_at_the_plan_changes_nothing(self):
        old = self.open_entry("agent-old", NOW - 500)
        _outcome, removed, first, second = self.two_worktree_sweep(
            entries=[old], entries_fn=lambda: [old]
        )
        self.assertEqual(sorted(removed), [first, second])

    def test_unreadable_live_reread_keeps_every_worktree(self):
        def raising():
            raise OSError("units unreadable")

        for live_fn in (raising, lambda: None):
            with self.subTest(live_fn=live_fn):
                self.setUp()
                outcome, removed, first, second = self.two_worktree_sweep(live_fn=live_fn)
                self.assertEqual(removed, [])
                self.assertEqual(
                    sorted(outcome.kept),
                    [(first, "live units unreadable"), (second, "live units unreadable")],
                )

    def test_unreadable_registry_reread_keeps_every_worktree(self):
        def raising():
            raise OSError("registry unreadable")

        for entries_fn in (raising, lambda: None):
            with self.subTest(entries_fn=entries_fn):
                self.setUp()
                outcome, removed, first, second = self.two_worktree_sweep(entries_fn=entries_fn)
                self.assertEqual(removed, [])
                self.assertEqual(
                    sorted(outcome.kept),
                    [
                        (first, "registry unreadable at apply"),
                        (second, "registry unreadable at apply"),
                    ],
                )

    def test_manual_reclaim_keeps_a_worktree_whose_unit_started_mid_sweep(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        removed = []
        out = io.StringIO()
        code = drive.manual_reclaim(
            [ops],
            now=NOW,
            out=out,
            err=io.StringIO(),
            max_paths=25,
            make_remove=lambda roots: removed.append,
            remove_image=removed.append,
            scan=lambda root: [],
            list_images=lambda prefix: [],
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: set(),
            entries=[],
            live=set(),
            entries_fn=lambda: [],
            live_fn=lambda: {("acme", 1102)},
            list_worktrees=lambda root, setting: empty_listing(),
            worktrees_setting=".worktrees/",
            state_path=None,
            env=self.env,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertEqual(code, drive.OK)
        self.assertEqual(removed, [])
        self.assertIn("a live unit holds ticket acme-1102", out.getvalue())

    def test_open_pr_worktree_stays_silent(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="feat/1102-slug",
                    category=gc.LIVE_REMOTE,
                    planned=False,
                    reason="branch is live-remote",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"feat/1102-slug": "open"}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertEqual(removed, [])
        self.assertFalse(any(path == kept for kept, _reason in outcome.kept))

    def test_non_ticket_open_pr_worktree_stays_silent(self):
        ops = self.write_ops()
        path = os.path.join(ops, "main", ".worktrees", "hotfix-foo")
        os.makedirs(path, exist_ok=True)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="hotfix/foo",
                    category=gc.LIVE_REMOTE,
                    planned=False,
                    reason="branch is live-remote",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"hotfix/foo": "open"}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertEqual(removed, [])
        self.assertFalse(any(path == kept for kept, _reason in outcome.kept))

    def test_non_ticket_planned_row_removed_without_a_live_unit(self):
        ops = self.write_ops()
        path = os.path.join(ops, "main", ".worktrees", "hotfix-foo")
        os.makedirs(path, exist_ok=True)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="hotfix/foo",
                    category=gc.MERGED_PR,
                    planned=True,
                    reason="branch merged-pr, clean",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"hotfix/foo": "merged"}, None),
            git_run=lambda args, cwd: None,
            live=frozenset(),
        )
        self.assertIn(path, removed)

    def test_non_ticket_planned_row_kept_when_live_unreadable(self):
        ops = self.write_ops()
        path = os.path.join(ops, "main", ".worktrees", "hotfix-foo")
        os.makedirs(path, exist_ok=True)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="hotfix/foo",
                    category=gc.MERGED_PR,
                    planned=True,
                    reason="branch merged-pr, clean",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"hotfix/foo": "merged"}, None),
            git_run=lambda args, cwd: None,
            live=None,
        )
        self.assertEqual(removed, [])
        self.assertIn((path, "live units unreadable"), outcome.kept)

    def test_ticket_planned_row_kept_when_live_unreadable(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
            live=None,
        )
        self.assertEqual(removed, [])
        self.assertIn((path, "live units unreadable"), outcome.kept)

    def test_planned_dangling_row_removed_when_live_unreadable(self):
        ops = self.write_ops()
        path = os.path.join(ops, "main", ".worktrees", "leftover-dir")
        os.makedirs(path, exist_ok=True)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            dangling=[gc.DanglingRow(path, True, "empty directory")],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({}, None),
            git_run=lambda args, cwd: None,
            live=None,
        )
        self.assertIn(path, removed)

    def test_unpushed_merged_worktree_is_kept_with_its_reason(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        plan = gc.Plan(
            repo="clone",
            base="main",
            base_ok=True,
            root=os.path.dirname(path),
            audits=[],
            registered=[
                gc.RegisteredRow(
                    path=path,
                    branch="feat/1102-slug",
                    category=gc.MERGED_PR,
                    planned=False,
                    reason="1 unpushed commit(s) outside the base",
                )
            ],
        )
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: plan,
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
        )
        self.assertEqual(removed, [])
        self.assertIn((path, "1 unpushed commit(s) outside the base"), outcome.kept)

    def test_merged_sweep_removes_the_worktree_never_the_branch(self):
        ops = self.write_ops()
        path = self.wt_path(ops)
        git_calls = []

        def git_run(args, cwd):
            git_calls.append(list(args))
            if "branch" in list(args):
                raise AssertionError(f"the sweep never deletes a branch: {args!r}")
            return None

        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(path),
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=git_run,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [path])
        self.assertFalse(any("branch" in call for call in git_calls))

    def test_transient_worktree_blip_notes_without_refusing(self):
        ops = self.write_ops()
        out, err = io.StringIO(), io.StringIO()

        def forge_down(clone):
            raise OSError("forge index unreadable")

        def no_plan(*args, **kwargs):
            raise AssertionError("an unreadable forge never reaches gc planning")

        code = drive.manual_reclaim(
            [ops],
            now=NOW,
            out=out,
            err=err,
            max_paths=25,
            make_remove=lambda roots: lambda path: None,
            remove_image=lambda image_id: None,
            scan=lambda root: [],
            list_images=lambda prefix: [],
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: set(),
            entries=[finished_entry("acme", 1102)],
            live=set(),
            list_worktrees=lambda root, setting: empty_listing(),
            worktrees_setting=".worktrees/",
            state_path=os.path.join(self.state, "drive-reclaim.json"),
            env=self.env,
            gc_plan=no_plan,
            pr_index_fn=forge_down,
            git_run=no_plan,
        )
        self.assertEqual(code, drive.OK)
        self.assertNotIn("reclaim skipped", out.getvalue())
        self.assertIn("reclaim note", out.getvalue())
        self.assertIn("forge index unreadable", out.getvalue())

    def test_worktrees_go_before_images(self):
        ops_toml = OPS_TOML + (
            "[hygiene.acme-dev]\n"
            'repo = "acme"\nkind = "image"\n'
            'prefix = "acme-dev"\nselector = "unreferenced"\nolder_than_days = 3\n'
            'tag_script = "bin/acme-tags"\n'
        )
        ops = self.write_ops(ops_toml)
        wt_path = self.wt_path(ops)
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed = self.sweep(
            ops,
            gc_plan=lambda clone, **kwargs: self.merged_plan(wt_path),
            pr_index_fn=lambda clone: ({"feat/1102-slug": "merged"}, None),
            git_run=lambda args, cwd: None,
            images=images,
            max_paths=1,
        )
        self.assertEqual(removed, [wt_path])


if __name__ == "__main__":
    unittest.main()
