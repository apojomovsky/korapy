"""Tests for korapy.disk: pressure, the reclaim plan, `--apply`, and the gate.

All seams are fakes. The real removal seam is parked behind
`_REAL_PRODUCTION_REMOVE` and replaced at module level with
`_forbidden_remove`, so any test reaching a real deletion by accident
fails; `_apply` patches in a contained fake, and exactly two tests
call the real seam directly
(`test_real_production_remove_contained_to_temp_dir` and
`test_real_production_remove_refuses_a_sibling_prefix`); the
`cmd_disk` apply tests reach it through the contained `run_disk`
helper instead, all only against temp dirs.
"""

import argparse
import inspect
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from korapy import disk, diskcli, doctor, gc, launch, settings
from tests.test_doctor import env as doctor_env

GB = 1024**3

_REAL_PRODUCTION_REMOVE = diskcli.production_remove


def _forbidden_remove(roots):
    def remove(path):
        raise AssertionError("tests must not reach the real removal seam")

    return remove


diskcli.production_remove = _forbidden_remove  # ty: ignore[invalid-assignment]


def _defined_here(target):
    """Whether this test module defines `target`: the one ownership test.

    Compared against this module by name, never against a parent class,
    so an alias to another module's class or function is never ours.
    """
    return getattr(target, "__module__", None) == __name__


def _target_reaches_marker(target, marker):
    try:
        source = inspect.getsource(target)
    except (OSError, TypeError):
        return False
    return marker in source


def _class_seam_users(cls, cls_name, marker, _seen=None):
    if _seen is None:
        _seen = frozenset()
    if id(cls) in _seen:
        return frozenset()
    _seen = _seen | {id(cls)}
    users = set()
    for member_name in cls.__dict__:
        if member_name == "test_no_test_reaches_a_real_removal":
            continue
        try:
            raw = inspect.getattr_static(cls, member_name)
        except AttributeError:
            continue
        if isinstance(raw, (staticmethod, classmethod)):
            targets = (raw.__func__,)
        elif isinstance(raw, property):
            targets = tuple(f for f in (raw.fget, raw.fset, raw.fdel) if f is not None)
        else:
            targets = (raw,)
        for target in targets:
            if not _defined_here(target):
                continue
            if inspect.isclass(target):
                if id(target) not in _seen:
                    users.update(
                        _class_seam_users(target, f"{cls_name}.{member_name}", marker, _seen)
                    )
                continue
            if not callable(target):
                continue
            if _target_reaches_marker(target, marker):
                users.add(f"{cls_name}.{member_name}")
                break
    return frozenset(users)


def _module_seam_users(namespace, marker):
    users = set()
    for func_name, func in namespace.items():
        if func_name in (
            "_direct_real_seam_users",
            "_target_reaches_marker",
            "_class_seam_users",
            "_module_seam_users",
            "test_no_test_reaches_a_real_removal",
        ):
            continue
        if inspect.isclass(func):
            continue
        if not callable(func):
            continue
        if not _defined_here(func):
            continue
        if _target_reaches_marker(func, marker):
            users.add(func_name)
    return frozenset(users)


def _direct_real_seam_users():
    """Qualified names of test members whose source reaches the real seam.

    Pins the module docstring's exception set: exactly two tests call
    `_REAL_PRODUCTION_REMOVE` directly, and the `cmd_disk` apply tests
    reach it only through the contained `HygieneDiskCliTest.run_disk`
    helper. A new direct caller or a second installer shows up here and
    fails the guard instead of letting the docstring go stale.

    Class members resolve through `inspect.getattr_static`, so plain
    methods, `@staticmethod`, `@classmethod` and `@property` members are
    all pinned. Only the defining class reports a member: inherited
    helpers are attributed to their base, not to every subclass. Nested
    classes recurse and report as `Outer.Inner.member`. A class or
    function alias pointing outside this module is ignored, not
    attributed (`_defined_here` decides both). Attribute
    aliases with no retrievable source (such as a `functools.partial`
    alias) are not pinned by this guard.
    """
    marker = "_REAL_PRODUCTION_REMOVE"
    users = set(_module_seam_users(globals(), marker))
    for cls_name, cls in globals().items():
        if not inspect.isclass(cls) or not _defined_here(cls):
            continue
        users.update(_class_seam_users(cls, cls_name, marker))
    return frozenset(users)


T0 = 1_700_000_000


def usage_free(free_gb, total_gb=100):
    def usage(path):
        return (total_gb * GB, (total_gb - free_gb) * GB, free_gb * GB)

    return usage


def roomy(path):
    return (100 * GB, 10 * GB, 90 * GB)


def finished_entry(repo, number, ended_ago=100):
    return {
        "id": f"agent-{repo}-{number}",
        "started_at": T0 - 2000,
        "last_seen": T0 - 2000,
        "ended_at": T0 - ended_ago,
        "ticket": {"project": "", "repo": repo, "number": number},
    }


def live_entry(repo, number):
    return {
        "id": f"agent-{repo}-{number}",
        "started_at": T0 - 10,
        "last_seen": T0,
        "ticket": {"project": "", "repo": repo, "number": number},
    }


class DiskCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-disk-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "state")
        self.cache = os.path.join(self.tmp.name, "cache")
        self.sessions = os.path.join(self.tmp.name, "sessions")
        for path in (self.state, self.cache, self.sessions):
            os.makedirs(path)
        self.roots = (self.state, self.cache, self.sessions)

    def plan(self, **overrides):
        args = {
            "state_dir": self.state,
            "cache_dir": self.cache,
            "sessions_dir": self.sessions,
            "roots": self.roots,
            "min_free_pct": 10,
            "min_free_gb": 5,
            "session_retention_days": 14,
            "usage": roomy,
            "walk": lambda path: 0,
            "now": T0,
            "entries": [],
            "list_fn": lambda: set(),
            "gc_rows": [],
        }
        args.update(overrides)
        return disk.plan(**args)

    def kinds(self, planned):
        return [(c.kind, c.path, c.safe) for c in planned.candidates]


class PressureTest(DiskCase):
    def reading(self, free_gb, total_gb=100, path="/x"):
        return disk.Reading(path, total_gb * GB, free_gb * GB)

    def test_ok_when_everything_fits(self):
        self.assertEqual(disk.pressure([self.reading(20)], min_free_pct=10, min_free_gb=5), "ok")

    def test_low_under_either_threshold(self):
        by_pct = disk.pressure([self.reading(9, total_gb=100)], min_free_pct=10, min_free_gb=5)
        by_gb = disk.pressure([self.reading(4, total_gb=30)], min_free_pct=10, min_free_gb=5)
        self.assertEqual(by_pct, "low")
        self.assertEqual(by_gb, "low")

    def test_critical_under_half_of_either_threshold(self):
        by_pct = disk.pressure([self.reading(4, total_gb=100)], min_free_pct=10, min_free_gb=5)
        by_gb = disk.pressure([self.reading(2, total_gb=30)], min_free_pct=10, min_free_gb=5)
        self.assertEqual(by_pct, "critical")
        self.assertEqual(by_gb, "critical")

    def test_critical_wins_over_low_on_another_filesystem(self):
        readings = [self.reading(9, path="/a"), self.reading(1, path="/b")]
        self.assertEqual(disk.pressure(readings, min_free_pct=10, min_free_gb=5), "critical")

    def test_unknown_when_a_path_cannot_be_read(self):
        def failing(path):
            raise OSError("no such device")

        readings = disk.read(["/a", "/b"], usage=failing)
        self.assertTrue(all(r.free is None for r in readings))
        self.assertEqual(disk.pressure(readings, min_free_pct=10, min_free_gb=5), "unknown")

    def test_low_outranks_unknown(self):
        readings = [
            self.reading(9, path="/a"),
            disk.Reading("/b", None, None),
        ]
        self.assertEqual(disk.pressure(readings, min_free_pct=10, min_free_gb=5), "low")

    def test_nonsense_readings_are_unknown(self):
        readings = disk.read(["/a"], usage=lambda path: (-1, 0, -5))
        self.assertEqual(disk.pressure(readings, min_free_pct=10, min_free_gb=5), "unknown")


class MeasureTest(DiskCase):
    def test_production_walk_counts_files_not_symlinks(self):
        outside = os.path.join(self.tmp.name, "outside.bin")
        with open(outside, "wb") as handle:
            handle.write(b"x" * 4096)
        target = os.path.join(self.state, "real.bin")
        with open(target, "wb") as handle:
            handle.write(b"y" * 100)
        os.symlink(outside, os.path.join(self.state, "link.bin"))
        os.symlink(target, os.path.join(self.state, "inner-link.bin"))
        size = disk.measure(self.state)
        self.assertGreaterEqual(size, 100)
        self.assertLess(size, 4096)

    def test_production_walk_skips_unreadable_dirs(self):
        self.assertEqual(disk.measure(os.path.join(self.tmp.name, "missing")), 0)


class PrBodyTest(DiskCase):
    def write_pr_body(self, name, age_s, size=10):
        path = os.path.join(self.cache, name)
        with open(path, "wb") as handle:
            handle.write(b"z" * size)
        os.utime(path, (T0 - age_s, T0 - age_s))
        return path

    def test_old_pr_body_is_a_safe_candidate(self):
        old = 8 * 24 * 3600
        path = self.write_pr_body("pr-12-abcdef.md", old, size=30)
        planned = self.plan(walk=lambda p: 30)
        rows = [c for c in planned.candidates if c.kind == "pr-body"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].path, path)
        self.assertTrue(rows[0].safe)
        self.assertIn("8d", rows[0].proof)

    def test_young_pr_body_is_not_planned(self):
        self.write_pr_body("pr-12-abcdef.md", 3600)
        planned = self.plan()
        self.assertEqual([c for c in planned.candidates if c.kind == "pr-body"], [])

    def test_non_matching_names_are_ignored(self):
        self.write_pr_body("notes.md", 30 * 24 * 3600)
        self.write_pr_body("pr-12", 30 * 24 * 3600)
        planned = self.plan()
        self.assertEqual([c for c in planned.candidates if c.kind == "pr-body"], [])

    def test_symlinked_pr_body_is_dropped_with_a_note(self):
        outside = os.path.join(self.tmp.name, "outside.md")
        with open(outside, "w", encoding="utf-8") as handle:
            handle.write("x")
        link = os.path.join(self.cache, "pr-99-abcdef.md")
        os.symlink(outside, link)
        planned = self.plan()
        self.assertEqual([c for c in planned.candidates if c.kind == "pr-body"], [])
        self.assertTrue(any("is a symlink" in n for n in planned.notes))

    def test_a_symlink_inside_the_roots_is_a_symlink_not_an_escape(self):
        inside = os.path.join(self.cache, "real.md")
        with open(inside, "w", encoding="utf-8") as handle:
            handle.write("x")
        os.symlink(inside, os.path.join(self.cache, "pr-98-abcdef.md"))
        planned = self.plan()
        notes = [n for n in planned.notes if "pr-98-abcdef.md" in n]
        self.assertEqual(len(notes), 1)
        self.assertIn("is a symlink", notes[0])
        self.assertNotIn("outside", notes[0])


class SessionTest(DiskCase):
    def make_session(self, repo, number, age_s=20 * 24 * 3600, size=0):
        path = os.path.join(self.sessions, f"{repo}-{number}")
        os.makedirs(path, exist_ok=True)
        with open(os.path.join(path, "activity.jsonl"), "wb") as handle:
            handle.write(b"q" * size)
        old = T0 - age_s
        for root, dirs, files in os.walk(path):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
            os.utime(root, (old, old))
        return path

    def test_done_old_idle_session_is_safe(self):
        path = self.make_session("demo", 7)
        entries = [finished_entry("demo", 7)]
        planned = self.plan(entries=entries, walk=lambda p: 41)
        rows = [c for c in planned.candidates if c.path == path]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "session")
        self.assertTrue(rows[0].safe)
        self.assertEqual(rows[0].bytes, 41)

    def test_session_with_a_live_unit_is_kept(self):
        self.make_session("demo", 7)
        planned = self.plan(entries=[finished_entry("demo", 7)], list_fn=lambda: {("demo", 7)})
        rows = [c for c in planned.candidates if c.kind == "session"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].safe)
        self.assertIn("live unit", rows[0].proof)

    def test_session_with_no_registry_entry_is_unproven(self):
        path = self.make_session("demo", 7)
        planned = self.plan(entries=[], walk=lambda p: 3)
        rows = [c for c in planned.candidates if c.path == path]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "unproven")
        self.assertFalse(rows[0].safe)
        self.assertIn("no registry entry", rows[0].proof)

    def test_session_with_an_open_entry_is_kept(self):
        self.make_session("demo", 7)
        planned = self.plan(entries=[live_entry("demo", 7)])
        rows = [c for c in planned.candidates if c.kind == "session"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].safe)
        self.assertIn("still open", rows[0].proof)

    def test_young_session_is_kept(self):
        self.make_session("demo", 7, age_s=3600)
        planned = self.plan(entries=[finished_entry("demo", 7)])
        rows = [c for c in planned.candidates if c.kind == "session"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0].safe)
        self.assertIn("retention", rows[0].proof)

    def test_unreadable_listing_keeps_every_session(self):
        def down():
            raise RuntimeError("bus gone")

        path = self.make_session("demo", 7)
        planned = self.plan(entries=[finished_entry("demo", 7)], list_fn=down)
        rows = [c for c in planned.candidates if c.path == path]
        self.assertFalse(rows[0].safe)
        self.assertTrue(any("unreadable" in n for n in planned.notes))

    def make_leaf(self, repo, number, role, gen, age_s=20 * 24 * 3600):
        leaf = os.path.join(self.sessions, f"{repo}-{number}", f"{role}-{gen}")
        os.makedirs(leaf, exist_ok=True)
        with open(os.path.join(leaf, "prompt.md"), "w", encoding="utf-8") as handle:
            handle.write("do the thing")
        old = T0 - age_s
        for root, dirs, files in os.walk(leaf):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
            os.utime(root, (old, old))
        return leaf

    def test_role_leaves_are_separate_safe_candidates(self):
        worker = self.make_leaf("demo", 7, "worker", 0)
        reviewer = self.make_leaf("demo", 7, "reviewer", 0)
        planned = self.plan(entries=[finished_entry("demo", 7)], walk=lambda p: 6)
        rows = {c.path: c for c in planned.candidates if c.kind == "session"}
        self.assertEqual(set(rows), {worker, reviewer})
        self.assertTrue(all(c.safe for c in rows.values()))
        self.assertTrue(all(c.bytes == 6 for c in rows.values()))

    def test_a_live_ticket_keeps_every_leaf(self):
        self.make_leaf("demo", 7, "worker", 0)
        self.make_leaf("demo", 7, "reviewer", 0)
        planned = self.plan(entries=[finished_entry("demo", 7)], list_fn=lambda: {("demo", 7)})
        rows = [c for c in planned.candidates if c.kind == "session"]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(not c.safe for c in rows))
        self.assertTrue(all("live unit" in c.proof for c in rows))

    def test_a_ticket_dir_with_only_reviews_is_never_safe(self):
        ticket = os.path.join(self.sessions, "demo-7")
        os.makedirs(os.path.join(ticket, "reviews"), exist_ok=True)
        with open(os.path.join(ticket, "reviews", "review-abc.json"), "w") as handle:
            handle.write("{}")
        planned = self.plan(entries=[finished_entry("demo", 7)], walk=lambda p: 1)
        rows = [c for c in planned.candidates if ticket in c.path]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "unproven")
        self.assertFalse(rows[0].safe)

    def test_mixed_ticket_reclaims_each_leaf_once_with_exact_bytes(self):
        ticket = self.make_session("demo", 7)
        worker = self.make_leaf("demo", 7, "worker", 0)
        reviewer = self.make_leaf("demo", 7, "reviewer", 0)
        old = T0 - 20 * 24 * 3600
        os.utime(ticket, (old, old))
        sizes = {worker: 100, reviewer: 200, ticket: 999}
        planned = self.plan(entries=[finished_entry("demo", 7)], walk=lambda p: sizes.get(p, 0))
        rows = {c.path: c for c in planned.candidates if c.kind == "session"}
        self.assertEqual(set(rows), {worker, reviewer})
        self.assertEqual(rows[worker].bytes, 100)
        self.assertEqual(rows[reviewer].bytes, 200)
        self.assertEqual(sum(c.bytes for c in rows.values()), 300)
        self.assertTrue(all(c.safe for c in rows.values()))


class WorktreeTest(DiskCase):
    def wt_plan(self, **overrides):
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt, exist_ok=True)
        args = {"roots": self.roots + (wt,)}
        args.update(overrides)
        return wt, self.plan(**args)

    def test_gc_rows_carry_over_unchanged(self):
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt, exist_ok=True)
        _wt, planned = self.wt_plan(
            gc_rows=[(os.path.join(wt, "one"), "landed on main", True)],
            walk=lambda p: 9,
        )
        rows = [c for c in planned.candidates if c.kind == "worktree"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].proof, "landed on main")
        self.assertTrue(rows[0].safe)

    def test_unplanned_gc_rows_are_not_candidates(self):
        planned = self.plan(gc_rows=[("/wt/one", "main checkout", False)])
        self.assertEqual([c for c in planned.candidates if c.kind == "worktree"], [])

    def test_gc_row_outside_roots_is_dropped(self):
        planned = self.plan(gc_rows=[("/elsewhere", "landed", True)])
        self.assertEqual([c for c in planned.candidates if c.kind == "worktree"], [])
        self.assertTrue(any("outside a declared root" in n for n in planned.notes))


class UnprovenTest(DiskCase):
    def test_big_directory_with_no_rule_is_listed_never_deleted(self):
        big = os.path.join(self.state, "blobs")
        os.makedirs(big)
        planned = self.plan(walk=lambda p: 2 * GB if p == big else 0)
        rows = [c for c in planned.candidates if c.path == big]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].kind, "unproven")
        self.assertFalse(rows[0].safe)

    def test_small_directories_stay_out_of_the_plan(self):
        small = os.path.join(self.state, "blobs")
        os.makedirs(small)
        planned = self.plan(walk=lambda p: 3)
        self.assertEqual(planned.candidates, ())

    def test_candidates_sort_largest_first(self):
        for name in ("a", "b"):
            os.makedirs(os.path.join(self.state, name))
        planned = self.plan(walk=lambda p: 5 * GB if p.endswith("a") else 2 * GB)
        self.assertGreater(planned.candidates[0].bytes, planned.candidates[1].bytes)


class ApplyTest(DiskCase):
    def write_pr_body(self, name, age_s):
        path = os.path.join(self.cache, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("draft")
        os.utime(path, (T0 - age_s, T0 - age_s))
        return path

    def apply(self, candidates, **overrides):
        removed = []
        args = {
            "remove": removed.append,
            "roots": self.roots,
            "session_retention_days": 14,
            "now": T0,
            "entries": [],
            "list_fn": lambda: set(),
        }
        args.update(overrides)
        result = disk.apply(candidates, **args)
        return result, removed

    def test_apply_removes_only_safe_pr_body_and_session(self):
        old = 8 * 24 * 3600
        pr = self.write_pr_body("pr-1-abcdef.md", old)
        session = os.path.join(self.sessions, "demo-3")
        os.makedirs(session)
        os.utime(session, (T0 - 20 * 24 * 3600, T0 - 20 * 24 * 3600))
        entries = [finished_entry("demo", 3)]
        big = os.path.join(self.state, "blobs")
        os.makedirs(big)
        candidates = self.plan(
            entries=entries, walk=lambda p: 10 if p != big else 2 * GB
        ).candidates
        removed = []

        def take(path):
            removed.append(path)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.remove(path)

        result = disk.apply(
            candidates,
            remove=take,
            roots=self.roots,
            session_retention_days=14,
            now=T0,
            entries=entries,
            list_fn=lambda: set(),
        )
        self.assertEqual(sorted(result.removed), sorted([pr, session]))
        self.assertFalse(os.path.exists(pr))
        self.assertFalse(os.path.exists(session))
        kept_paths = [p for p, _ in result.kept]
        self.assertIn(big, kept_paths)
        self.assertTrue(os.path.isdir(big))

    def test_apply_keeps_a_file_touched_since_the_plan(self):
        old = 8 * 24 * 3600
        pr = self.write_pr_body("pr-1-abcdef.md", old)
        planned = self.plan(walk=lambda p: 5).candidates
        os.utime(pr, (T0, T0))
        result, removed = self.apply(planned)
        self.assertEqual(result.removed, [])
        self.assertEqual([p for p, _ in result.kept], [pr])
        self.assertTrue(os.path.isfile(pr))

    def test_apply_keeps_a_session_with_a_new_live_unit(self):
        old = 20 * 24 * 3600
        session = os.path.join(self.sessions, "demo-3")
        os.makedirs(session)
        os.utime(session, (T0 - old, T0 - old))
        entries = [finished_entry("demo", 3)]
        planned = self.plan(entries=entries, walk=lambda p: 5).candidates
        result, _ = self.apply(planned, entries=entries, list_fn=lambda: {("demo", 3)})
        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.isdir(session))

    def test_apply_keeps_a_session_whose_entry_reopened(self):
        old = 20 * 24 * 3600
        session = os.path.join(self.sessions, "demo-3")
        os.makedirs(session)
        os.utime(session, (T0 - old, T0 - old))
        planned = self.plan(entries=[finished_entry("demo", 3)], walk=lambda p: 5).candidates
        result, _ = self.apply(planned, entries=[live_entry("demo", 3)])
        self.assertEqual(result.removed, [])
        self.assertTrue(os.path.isdir(session))

    def test_removal_failures_are_kept_with_their_reason(self):
        old = 8 * 24 * 3600
        pr = self.write_pr_body("pr-1-abcdef.md", old)
        planned = self.plan(walk=lambda p: 5).candidates

        def fail(path):
            raise OSError("read-only")

        result = disk.apply(
            planned,
            remove=fail,
            roots=self.roots,
            session_retention_days=14,
            now=T0,
            entries=[],
            list_fn=lambda: set(),
        )
        self.assertEqual(result.removed, [])
        self.assertEqual(result.kept, [(pr, "read-only")])

    # -- seams have no default ------------------------------------------------

    def test_removal_seam_is_required(self):
        for func in (disk.read, disk.plan, disk.apply):
            with self.subTest(func=func.__name__):
                params = inspect.signature(func).parameters
                for name in ("usage", "walk", "remove", "list_fn"):
                    if name in params:
                        self.assertEqual(
                            params[name].default,
                            inspect.Parameter.empty,
                            f"{func.__name__}.{name} must stay required",
                        )
        self.assertEqual(
            inspect.signature(disk.refusal_text).parameters["usage"].default,
            inspect.Parameter.empty,
        )

    def test_no_test_reaches_a_real_removal(self):
        self.assertIs(diskcli.production_remove, _forbidden_remove)
        self.assertEqual(
            _direct_real_seam_users(),
            frozenset(
                {
                    "ApplyTest.test_real_production_remove_contained_to_temp_dir",
                    "ApplyTest.test_real_production_remove_refuses_a_sibling_prefix",
                    "HygieneDiskCliTest.run_disk",
                }
            ),
        )

    def test_real_production_remove_contained_to_temp_dir(self):
        remove = _REAL_PRODUCTION_REMOVE(self.roots)
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, True)
        with self.assertRaises(gc.GcError):
            remove(outside)
        with self.assertRaises(gc.GcError):
            remove(self.tmp.name)
        target = os.path.join(self.cache, "gone.md")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        remove(target)
        self.assertFalse(os.path.exists(target))
        self.assertTrue(os.path.isdir(outside))

    def test_real_production_remove_refuses_a_sibling_prefix(self):
        remove = _REAL_PRODUCTION_REMOVE(self.roots)
        real_roots = tuple(os.path.realpath(r) for r in self.roots)
        sibling = os.path.realpath(self.cache) + "-evil"
        os.makedirs(sibling, exist_ok=True)
        self.addCleanup(shutil.rmtree, sibling, True)
        target = os.path.join(sibling, "x")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("x")
        self.assertFalse(disk._inside(os.path.realpath(target), real_roots))
        with self.assertRaises(gc.GcError):
            remove(target)
        self.assertTrue(os.path.isfile(target))


class RefusalTest(DiskCase):
    def resolved(self, pct=10, gb=5):
        return {"disk.min_free_pct": pct, "disk.min_free_gb": gb}

    def test_ok_and_low_and_unknown_never_refuse(self):
        self.assertIsNone(disk.refusal_text(self.resolved(), usage=roomy))
        self.assertIsNone(disk.refusal_text(self.resolved(), usage=usage_free(9)))
        self.assertIsNone(
            disk.refusal_text(self.resolved(), usage=lambda path: (_ for _ in ()).throw(OSError()))
        )

    def test_critical_refuses_naming_the_filesystem_and_free_space(self):
        refusal = disk.refusal_text(self.resolved(), usage=usage_free(1))
        self.assertIsNotNone(refusal)
        self.assertIn("disk critically low, try later", refusal)
        self.assertIn("free", refusal)


class LaunchGateTest(DiskCase):
    def target(self):
        return SimpleNamespace(
            repo="demo",
            prefix="korapy-agent-",
            root="",
            cap=1,
            resolved=settings.resolve(env={}),
        )

    def dirs(self):
        return mock.patch.dict(
            os.environ,
            {
                "KORAPY_STATE": self.state,
                "KORAPY_CACHE": self.cache,
                "KORAPY_SESSIONS": self.sessions,
            },
        )

    def test_admit_refuses_at_critical(self):
        with self.dirs():
            with self.assertRaises(launch.CapFull) as ctx:
                launch.admit(
                    self.target(),
                    5,
                    list_fn=lambda prefix: [],
                    usage=usage_free(1),
                    host_ledger_fn=lambda: {},
                )
        self.assertEqual(ctx.exception.exit_code, 75)
        self.assertIn("disk critically low", str(ctx.exception))

    def test_admit_passes_at_low(self):
        with self.dirs():
            launch.admit(
                self.target(),
                5,
                list_fn=lambda prefix: [],
                usage=usage_free(9),
                host_ledger_fn=lambda: {},
            )

    def test_launch_and_resume_require_the_usage_seam(self):
        for func in (launch.admit, launch.launch, launch.resume):
            self.assertEqual(
                inspect.signature(func).parameters["usage"].default,
                inspect.Parameter.empty,
            )


class DoctorTest(unittest.TestCase):
    def test_disk_row_shapes(self):
        self.assertNotIn("disk", [c.name for c in doctor.run_checks(_env(None))])
        self.assertEqual(doctor.run_checks(_env("ok"))[-1].status, "ok")
        self.assertEqual(doctor.run_checks(_env("low"))[-1].status, "warn")
        self.assertEqual(doctor.run_checks(_env("critical"))[-1].status, "fail")
        self.assertEqual(doctor.run_checks(_env("unknown"))[-1].status, "warn")
        self.assertEqual(doctor.run_checks(_env("low"))[-1].name, "disk")

    def test_critical_disk_is_exit_1_not_3(self):
        self.assertEqual(doctor.exit_code(doctor.run_checks(_env("critical"))), 1)
        self.assertEqual(doctor.exit_code(doctor.run_checks(_env("low"))), 0)


def _env(pressure):
    return doctor_env(disk=pressure)


class CliTest(DiskCase):
    def run_disk(self, args, live=None, gc_rows=None):
        with mock.patch.dict(
            os.environ,
            {
                "KORAPY_STATE": self.state,
                "KORAPY_CACHE": self.cache,
                "KORAPY_SESSIONS": self.sessions,
                "KORAPY_CONFIG": os.path.join(self.tmp.name, "config"),
            },
        ):
            with mock.patch.object(diskcli.settings, "find_root", return_value=None):
                with mock.patch.object(
                    diskcli, "production_live", return_value=set() if live is None else live
                ):
                    with mock.patch.object(
                        diskcli,
                        "production_gc_rows",
                        return_value=([] if gc_rows is None else gc_rows, []),
                    ):
                        with mock.patch.object(diskcli, "production_remove", _forbidden_remove):
                            out, err = io.StringIO(), io.StringIO()
                            with redirect_stdout(out), redirect_stderr(err):
                                code = diskcli.cmd_disk(args)
        return code, out.getvalue(), err.getvalue()

    def test_disk_prints_pressure_and_plan(self):
        code, out, _ = self.run_disk(argparse.Namespace(json=False, apply=False))
        self.assertEqual(code, 0)
        self.assertIn("pressure:", out)

    def test_disk_json_carries_a_pressure_field(self):
        code, out, _ = self.run_disk(argparse.Namespace(json=True, apply=False))
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertIn(doc["pressure"], ("ok", "low", "critical", "unknown"))
        self.assertIn("candidates", doc)

    def test_disk_exit_is_zero_whatever_the_pressure(self):
        with mock.patch.object(disk, "read", return_value=[disk.Reading("/x", 100 * GB, GB)]):
            code, out, _ = self.run_disk(argparse.Namespace(json=False, apply=False))
        self.assertEqual(code, 0)
        self.assertIn("pressure: critical", out)

    def test_settings_register_disk_keys(self):
        from korapy import settings

        self.assertEqual(settings.REGISTRY["disk.min_free_pct"].default, 10)
        self.assertEqual(settings.REGISTRY["disk.min_free_gb"].default, 5)
        self.assertEqual(settings.REGISTRY["disk.session_retention_days"].default, 14)
        self.assertIn("korapy.disk", settings.PROVIDERS)


class ManagedSweepTest(DiskCase):
    def test_a_managed_root_skips_the_big_dir_sweep(self):
        managed = os.path.join(self.cache, "acme-builds")
        os.makedirs(managed)
        sizes = lambda path: 2 * GB if path == managed else 0
        bare = self.plan(walk=sizes)
        self.assertTrue(any(c.path == managed and c.kind == "unproven" for c in bare.candidates))
        covered = self.plan(walk=sizes, managed=(managed,))
        self.assertFalse(any(c.path == managed for c in covered.candidates))

    def test_unmanaged_big_dirs_still_report(self):
        managed = os.path.join(self.cache, "acme-builds")
        other = os.path.join(self.cache, "blobs")
        os.makedirs(managed)
        os.makedirs(other)
        sizes = lambda path: 2 * GB if path in (managed, other) else 0
        planned = self.plan(walk=sizes, managed=(managed,))
        self.assertFalse(any(c.path == managed for c in planned.candidates))
        self.assertTrue(any(c.path == other and c.kind == "unproven" for c in planned.candidates))

    def test_a_managed_session_leaf_is_skipped(self):
        path = os.path.join(self.sessions, "demo-7")
        os.makedirs(path)
        old = T0 - 20 * 24 * 3600
        os.utime(path, (old, old))
        entries = [finished_entry("demo", 7)]
        bare = self.plan(entries=entries, walk=lambda p: 5)
        self.assertTrue(any(c.path == path and c.kind == "session" for c in bare.candidates))
        covered = self.plan(entries=entries, walk=lambda p: 5, managed=(path,))
        self.assertFalse(any(c.path == path for c in covered.candidates))

    def test_a_managed_gc_row_is_skipped(self):
        wt = os.path.join(self.tmp.name, "wt")
        os.makedirs(wt)
        target = os.path.join(wt, "one")
        os.makedirs(target)
        rows = [(target, "landed on main", True)]
        bare = self.plan(roots=self.roots + (wt,), walk=lambda p: 9, gc_rows=rows)
        self.assertTrue(any(c.path == target and c.kind == "worktree" for c in bare.candidates))
        covered = self.plan(roots=self.roots + (wt,), walk=lambda p: 9, gc_rows=rows, managed=(wt,))
        self.assertFalse(any(c.path == target for c in covered.candidates))


class HygieneWireTest(DiskCase):
    def test_to_disk_candidate_preserves_fields(self):
        from korapy import hygiene

        row = hygiene.Candidate("hygiene-dir", "/x/build-1", 9, "proof", True)
        found = diskcli.to_disk_candidate(row)
        self.assertEqual(
            (found.kind, found.path, found.bytes, found.proof, found.safe),
            ("hygiene-dir", "/x/build-1", 9, "proof", True),
        )

    def test_split_candidates_separates_hygiene_kinds(self):
        from korapy import hygiene

        rows = [
            disk.Candidate("session", "/s/a", 1, "p", True),
            disk.Candidate(hygiene.HYGIENE_DIR, "/c/b", 2, "p", True),
            disk.Candidate(hygiene.HYGIENE_SESSION, "/s/c", 3, "p", False),
            disk.Candidate(hygiene.HYGIENE_IMAGE, "deadbee", 4, "p", True),
        ]
        core, extra = diskcli.split_candidates(rows)
        self.assertEqual([c.path for c in core], ["/s/a"])
        self.assertEqual([c.path for c in extra], ["/c/b", "/s/c", "deadbee"])

    def test_production_scan_lists_files_dirs_and_links(self):
        from korapy import hygiene

        root = os.path.join(self.cache, "scan-root")
        os.makedirs(os.path.join(root, "sub"))
        with open(os.path.join(root, "sub", "blob.bin"), "wb") as handle:
            handle.write(b"x" * 64)
        with open(os.path.join(root, "top.txt"), "wb") as handle:
            handle.write(b"y" * 32)
        os.symlink(os.path.join(root, "top.txt"), os.path.join(root, "link.txt"))
        found = {entry.path: entry for entry in diskcli.production_scan(root)}
        self.assertEqual(
            set(found),
            {os.path.join(root, name) for name in ("sub", "top.txt", "link.txt")},
        )
        self.assertTrue(found[os.path.join(root, "link.txt")].is_symlink)
        self.assertFalse(found[os.path.join(root, "sub")].is_symlink)
        self.assertIsNotNone(found[os.path.join(root, "sub")].mtime)
        self.assertGreaterEqual(found[os.path.join(root, "sub")].size, 64)
        self.assertIsInstance(found[os.path.join(root, "top.txt")], hygiene.DirEntry)

    def test_production_scan_of_a_missing_root_is_empty(self):
        self.assertEqual(diskcli.production_scan(os.path.join(self.tmp.name, "gone")), [])

    def fake_run(self, stdout="", returncode=0, error=None):
        def run(args):
            if error is not None:
                raise error
            self.assertEqual(args[0], "images" if "images" in args else "ps")
            return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="nope")

        return run

    def test_production_list_images_parses_format_rows(self):
        from korapy import hygiene

        stdout = (
            "acme-dev\taa00001\tsha256:abc123\t2026-11-20 10:00:00 +0000 UTC\t2.5GB\n"
            "acme-dev\taa00002\tabc123\t2026-11-20 10:00:00 +0000 UTC\t500MB\n"
            "broken line\n"
        )
        rows = diskcli.production_list_images("acme-dev", run=self.fake_run(stdout))
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            (rows[0].repository, rows[0].tag, rows[0].id), ("acme-dev", "aa00001", "abc123")
        )
        self.assertIsInstance(rows[0], hygiene.ImageEntry)
        self.assertGreater(rows[0].created, 0)
        self.assertEqual(rows[0].size, 2_500_000_000)
        self.assertEqual(rows[1].size, 500_000_000)

    def test_production_list_images_reads_failures_as_none(self):
        self.assertIsNone(
            diskcli.production_list_images("acme-dev", run=self.fake_run("", returncode=1))
        )
        self.assertIsNone(
            diskcli.production_list_images(
                "acme-dev", run=self.fake_run(error=OSError("no docker"))
            )
        )

    def test_production_list_containers_parses_format_rows(self):
        stdout = "c1\tsha256:abc123\tdev-box\nbroken\nc2\tacme-dev:aa00002\t\n"
        rows = diskcli.production_list_containers(run=self.fake_run(stdout))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].image, rows[0].name), ("sha256:abc123", "dev-box"))

    def test_production_list_containers_reads_failures_as_none(self):
        self.assertIsNone(diskcli.production_list_containers(run=self.fake_run("", returncode=1)))
        self.assertIsNone(
            diskcli.production_list_containers(run=self.fake_run(error=OSError("down")))
        )

    def test_production_remove_image_names_the_id(self):
        seen = []

        def run(args):
            seen.append(args)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        diskcli.production_remove_image("abc123", run=run)
        self.assertEqual(seen, [["rmi", "abc123"]])

    def test_production_live_tags_runs_the_script_once_per_checkout(self):
        seen = []

        def run(args):
            seen.append(args)
            tag = {"/main": "acme-dev:main", "/wt/1": "acme-dev:aa00001"}[args[1]]
            return SimpleNamespace(returncode=0, stdout=tag + "\nextra\n", stderr="")

        tags = diskcli.production_live_tags("/ops/bin/acme-tags", ["/main", "/wt/1"], run=run)
        self.assertEqual(tags, {"acme-dev:main", "acme-dev:aa00001"})
        self.assertEqual(seen, [["/ops/bin/acme-tags", "/main"], ["/ops/bin/acme-tags", "/wt/1"]])

    def test_production_live_tags_reads_failures_as_none(self):
        self.assertIsNone(
            diskcli.production_live_tags(
                "/s",
                ["/main"],
                run=lambda args: SimpleNamespace(returncode=1, stdout="", stderr=""),
            )
        )
        self.assertIsNone(
            diskcli.production_live_tags(
                "/s", ["/main"], run=lambda args: (_ for _ in ()).throw(OSError("gone"))
            )
        )
        self.assertIsNone(
            diskcli.production_live_tags(
                "/s",
                ["/main"],
                run=lambda args: SimpleNamespace(returncode=0, stdout="\n", stderr=""),
            )
        )

    def test_production_live_tags_reads_a_bare_tag_as_none(self):
        def run(args):
            tag = {"/main": "acme-dev:main", "/wt/1": "aa00001"}[args[1]]
            return SimpleNamespace(returncode=0, stdout=tag + "\n", stderr="")

        self.assertIsNone(diskcli.production_live_tags("/s", ["/main", "/wt/1"], run=run))

    def test_production_live_tags_reads_whitespace_tag_as_none(self):
        def run(args):
            tag = {"/main": "acme-dev:main", "/wt/1": "acme-dev : aa00001"}[args[1]]
            return SimpleNamespace(returncode=0, stdout=tag + "\n", stderr="")

        self.assertIsNone(diskcli.production_live_tags("/s", ["/main", "/wt/1"], run=run))

    def test_production_live_tags_of_no_checkouts_is_empty(self):
        def fail(args):
            raise AssertionError("no script may run without checkouts")

        self.assertEqual(diskcli.production_live_tags("/s", [], run=fail), set())

    def test_image_live_tags_resolves_each_rule_script(self):
        from korapy import hygiene

        rules = hygiene.check_table(
            {
                "dev": {
                    "repo": "acme",
                    "kind": "image",
                    "prefix": "acme-dev",
                    "selector": "unreferenced",
                    "tag_script": "bin/acme-tags",
                }
            },
            "korapy.toml",
        )
        listing = diskcli.WorktreeListing(
            pairs=(("/wt/1", "acme"),), mains=("/main",), notes=(), failed=False
        )
        seen = []
        tags = diskcli.image_live_tags(
            "/ops",
            rules,
            listing,
            resolve=lambda script, checkouts: (
                seen.append((script, checkouts)) or {"acme-dev:aa00001"}
            ),
        )
        self.assertEqual(tags, {"acme-dev:aa00001"})
        ((script, checkouts),) = seen
        self.assertEqual(script, "/ops/bin/acme-tags")
        self.assertEqual(sorted(checkouts), ["/main", "/wt/1"])

    def test_image_live_tags_of_a_failed_listing_is_unknown(self):
        from korapy import hygiene

        rules = hygiene.check_table(
            {
                "dev": {
                    "repo": "acme",
                    "kind": "image",
                    "prefix": "acme-dev",
                    "selector": "unreferenced",
                    "tag_script": "bin/acme-tags",
                }
            },
            "korapy.toml",
        )
        listing = diskcli.WorktreeListing(pairs=(), mains=(), notes=("down",), failed=True)

        def fail(script, checkouts):
            raise AssertionError("no script may run without checkouts")

        self.assertIsNone(diskcli.image_live_tags("/ops", rules, listing, resolve=fail))

    def test_production_remove_image_raises_on_failure(self):
        def run(args):
            return SimpleNamespace(returncode=1, stdout="", stderr="is in use")

        with self.assertRaisesRegex(gc.GcError, "is in use"):
            diskcli.production_remove_image("abc123", run=run)

    def write_ops(self, text):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        return ops

    def test_ticket_worktrees_lists_pairs_and_mains(self):
        ops = self.write_ops('[[repo]]\nname = "acme"\nclone.path = "main"\n')
        porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"

        def run(args, cwd):
            self.assertEqual(args[:2], ["worktree", "list"])
            return SimpleNamespace(returncode=0, stdout=porcelain, stderr="")

        listing = diskcli.ticket_worktrees(ops, ".worktrees/", run=run)
        self.assertFalse(listing.failed)
        self.assertEqual(listing.notes, ())
        self.assertIn(("/wt/acme/.worktrees/1102-slug", "acme"), listing.pairs)
        self.assertEqual(listing.mains, (os.path.realpath(os.path.join(ops, "main")),))

    def test_an_undecodable_worktree_path_fails_the_listing(self):
        ops = self.write_ops('[[repo]]\nname = "acme"\nclone.path = "main"\n')
        for path, reason in (("/wt/5-caf\ufffd", "not valid UTF-8"), ("/wt/5-a\nb", "listing")):

            def run(args, cwd, path=path):
                text = f"worktree {path}\nbranch refs/heads/feat/5-a\n"
                return SimpleNamespace(returncode=0, stdout=text, stderr="")

            with self.subTest(path=ascii(path)):
                listing = diskcli.ticket_worktrees(ops, ".worktrees/", run=run)
                self.assertTrue(listing.failed)
                self.assertEqual(listing.pairs, ())
                self.assertIn(reason, listing.notes[0])

    def test_ticket_worktrees_reports_a_failed_listing(self):
        ops = self.write_ops('[[repo]]\nname = "acme"\nclone.path = "main"\n')

        def run(args, cwd):
            raise OSError("git is gone")

        listing = diskcli.ticket_worktrees(ops, ".worktrees/", run=run)
        self.assertTrue(listing.failed)
        self.assertEqual(listing.pairs, ())
        self.assertTrue(any("acme" in note for note in listing.notes))


OPS_TOML = (
    '[[repo]]\nname = "acme"\nclone.path = "main"\n'
    "[hygiene.acme-builds]\n"
    'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
    'path = "acme/builds"\nselector = "worktree"\n'
    'owner = "worktree"\ntemplate = "build-{worktree}"\n'
)


class HygieneDiskCliTest(DiskCase):
    def write_ops(self):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(OPS_TOML)
        return ops

    def old_build_dir(self):
        target = os.path.join(self.cache, "acme", "builds", "build-1102-slug")
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "wb") as handle:
            handle.write(b"z" * 128)
        old = T0 - 9 * 3600
        for root, dirs, files in os.walk(os.path.join(self.cache, "acme")):
            for name in dirs + files:
                os.utime(os.path.join(root, name), (old, old))
            os.utime(root, (old, old))
        return target

    def run_disk(self, ops, args):
        with mock.patch.dict(
            os.environ,
            {
                "KORAPY_STATE": self.state,
                "KORAPY_CACHE": self.cache,
                "KORAPY_SESSIONS": self.sessions,
                "KORAPY_CONFIG": os.path.join(self.tmp.name, "config"),
            },
        ):
            with mock.patch.object(diskcli.settings, "find_root", return_value=ops):
                with mock.patch.object(diskcli, "production_live", return_value=set()):
                    with mock.patch.object(diskcli, "production_gc_rows", return_value=([], [])):
                        with mock.patch.object(
                            gc,
                            "git",
                            return_value=SimpleNamespace(returncode=0, stdout="", stderr=""),
                        ):
                            with mock.patch.object(
                                diskcli,
                                "production_remove",
                                _REAL_PRODUCTION_REMOVE,
                            ):
                                out, err = io.StringIO(), io.StringIO()
                                with redirect_stdout(out), redirect_stderr(err):
                                    code = diskcli.cmd_disk(args)
        return code, out.getvalue(), err.getvalue()

    def test_disk_plans_hygiene_rows(self):
        target = self.old_build_dir()
        code, out, _ = self.run_disk(self.write_ops(), argparse.Namespace(json=True, apply=False))
        self.assertEqual(code, 0)
        doc = json.loads(out)
        rows = [c for c in doc["candidates"] if c["path"] == target]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "hygiene-dir")
        self.assertTrue(rows[0]["safe"])
        self.assertIn("gone", rows[0]["proof"])

    def test_disk_apply_removes_a_still_safe_hygiene_row(self):
        target = self.old_build_dir()
        code, out, err = self.run_disk(self.write_ops(), argparse.Namespace(json=True, apply=True))
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertIn(target, doc["apply"]["removed"])
        self.assertFalse(os.path.exists(target))
        self.assertIn("applied: removed", err)

    IMAGE_OPS_TOML = (
        OPS_TOML + "[hygiene.acme-dev]\n"
        'repo = "acme"\nkind = "image"\n'
        'prefix = "acme-dev"\nselector = "unreferenced"\nolder_than_days = 3\n'
        'tag_script = "bin/acme-tags"\n'
    )
    IMAGE_ID = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"

    def fake_images(self):
        from korapy import hygiene

        return [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=self.IMAGE_ID,
                created=T0 - 8 * 24 * 3600,
                size=2_000_000_000,
            )
        ]

    def run_disk_images(self, ops, args):
        with mock.patch.object(diskcli, "production_list_images", return_value=self.fake_images()):
            with mock.patch.object(diskcli, "production_list_containers", return_value=[]):
                with mock.patch.object(diskcli, "production_live_tags", return_value=set()):
                    return self.run_disk(ops, args)

    def write_image_ops(self):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(self.IMAGE_OPS_TOML)
        return ops

    def test_disk_plans_image_rows_beside_dir_rows(self):
        target = self.old_build_dir()
        code, out, _ = self.run_disk_images(
            self.write_image_ops(), argparse.Namespace(json=True, apply=False)
        )
        self.assertEqual(code, 0)
        doc = json.loads(out)
        rows = [c for c in doc["candidates"] if c["path"] == target]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["safe"])
        image_rows = [c for c in doc["candidates"] if c["kind"] == "hygiene-image"]
        self.assertEqual(len(image_rows), 1)
        self.assertEqual(image_rows[0]["path"], self.IMAGE_ID)
        self.assertTrue(image_rows[0]["safe"])
        self.assertIn("no container uses it", image_rows[0]["proof"])
        self.assertFalse(any("not planned yet" in note for note in doc["notes"]))

    def test_disk_apply_removes_a_safe_image_through_remove_image(self):
        removed = []
        target = self.old_build_dir()
        with mock.patch.object(diskcli, "production_remove_image", removed.append):
            code, out, err = self.run_disk_images(
                self.write_image_ops(), argparse.Namespace(json=True, apply=True)
            )
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertIn(self.IMAGE_ID, doc["apply"]["removed"])
        self.assertEqual(removed, [self.IMAGE_ID])
        self.assertIn(target, doc["apply"]["removed"])
        self.assertFalse(os.path.exists(target))

    def test_disk_keeps_an_image_referenced_at_apply(self):
        from korapy import hygiene

        removed = []
        ops = self.write_image_ops()
        rows = self.fake_images()
        late_container = [hygiene.ContainerEntry(image=f"sha256:{self.IMAGE_ID}", name="dev-box")]
        with mock.patch.object(diskcli, "production_list_images", return_value=rows):
            with mock.patch.object(
                diskcli, "production_list_containers", side_effect=[[], late_container]
            ):
                with mock.patch.object(diskcli, "production_live_tags", return_value=set()):
                    with mock.patch.object(diskcli, "production_remove_image", removed.append):
                        code, out, _ = self.run_disk(ops, argparse.Namespace(json=True, apply=True))
        self.assertEqual(code, 0)
        doc = json.loads(out)
        plans = [c for c in doc["candidates"] if c["path"] == self.IMAGE_ID]
        self.assertEqual(len(plans), 1)
        self.assertTrue(plans[0]["safe"])
        self.assertNotIn(self.IMAGE_ID, doc["apply"]["removed"])
        self.assertEqual(removed, [])
        self.assertTrue(
            any(
                row["path"] == self.IMAGE_ID and "dev-box" in row["reason"]
                for row in doc["apply"]["kept"]
            )
        )


class SeamGuardResolutionTest(unittest.TestCase):
    """The seam guard must see plain, static and class methods alike."""

    SENTINEL = "PIN_SENTINEL_XYZ"

    def test_plain_method_reaches_marker(self):
        class Dummy:
            def plain(self):
                return "PIN_SENTINEL_XYZ"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.plain"}),
        )

    def test_classmethod_reaches_marker(self):
        class Dummy:
            @classmethod
            def cm(cls):
                return "PIN_SENTINEL_XYZ"

            def plain(self):
                return "ok"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.cm"}),
        )

    def test_staticmethod_reaches_marker(self):
        class Dummy:
            @staticmethod
            def sm():
                return "PIN_SENTINEL_XYZ"

            def plain(self):
                return "ok"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.sm"}),
        )

    def test_members_without_marker_are_ignored(self):
        class Dummy:
            value = 3

            def plain(self):
                return "ok"

            @classmethod
            def cm(cls):
                return "ok"

            @staticmethod
            def sm():
                return "ok"

        self.assertEqual(_class_seam_users(Dummy, "Dummy", self.SENTINEL), frozenset())

    def test_property_getter_reaches_marker(self):
        class Dummy:
            @property
            def prop(self):
                return "PIN_SENTINEL_XYZ"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.prop"}),
        )

    def test_property_setter_reaches_marker(self):
        class Dummy:
            @property
            def prop(self):
                return self._prop

            @prop.setter
            def prop(self, value):
                self._prop = "PIN_SENTINEL_XYZ"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.prop"}),
        )

    def test_property_deleter_reaches_marker(self):
        class Dummy:
            @property
            def prop(self):
                return "ok"

            @prop.deleter
            def prop(self):
                return "PIN_SENTINEL_XYZ"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.prop"}),
        )

    def test_self_alias_terminates_without_users(self):
        class Dummy:
            def plain(self):
                return "ok"

        setattr(Dummy, "self", Dummy)
        self.assertEqual(_class_seam_users(Dummy, "Dummy", self.SENTINEL), frozenset())

    def test_foreign_class_alias_is_ignored(self):
        class Foreign:
            def helper(self):
                return "PIN_SENTINEL_XYZ"

        Foreign.__module__ = "foreign.module"

        class Dummy:
            Alias = Foreign

            def plain(self):
                return "ok"

        self.assertEqual(_class_seam_users(Dummy, "Dummy", self.SENTINEL), frozenset())

    def test_foreign_function_aliases_are_ignored(self):
        def foreign(*args):
            return "PIN_SENTINEL_XYZ"

        def local(*args):
            return "PIN_SENTINEL_XYZ"

        foreign.__module__ = "foreign.module"

        def members(func):
            return {
                "plain": func,
                "static": staticmethod(func),
                "bound": classmethod(func),
                "prop": property(func),
            }

        self.assertEqual(
            _class_seam_users(type("Dummy", (), members(foreign)), "Dummy", self.SENTINEL),
            frozenset(),
        )
        self.assertEqual(
            _class_seam_users(type("Dummy", (), members(local)), "Dummy", self.SENTINEL),
            frozenset({"Dummy.plain", "Dummy.static", "Dummy.bound", "Dummy.prop"}),
        )

    def test_ownership_never_follows_the_parent_class_module(self):
        class Nested:
            def helper(self):
                return "PIN_SENTINEL_XYZ"

        class Parent:
            Inner = Nested

        Parent.__module__ = "foreign.module"
        self.assertEqual(
            _class_seam_users(Parent, "Parent", self.SENTINEL),
            frozenset({"Parent.Inner.helper"}),
        )
        Nested.__module__ = "foreign.module"
        self.assertEqual(_class_seam_users(Parent, "Parent", self.SENTINEL), frozenset())

    def test_inherited_members_attribute_to_the_defining_class(self):
        class Base:
            def helper(self):
                return "PIN_SENTINEL_XYZ"

        class Sub(Base):
            pass

        self.assertEqual(
            _class_seam_users(Base, "Base", self.SENTINEL),
            frozenset({"Base.helper"}),
        )
        self.assertEqual(_class_seam_users(Sub, "Sub", self.SENTINEL), frozenset())

    def test_nested_class_method_reaches_marker(self):
        class Dummy:
            class Nested:
                def helper(self):
                    return "PIN_SENTINEL_XYZ"

            def plain(self):
                return "ok"

        self.assertEqual(
            _class_seam_users(Dummy, "Dummy", self.SENTINEL),
            frozenset({"Dummy.Nested.helper"}),
        )

    def test_module_level_function_reaches_marker(self):
        def probe():
            return "PIN_SENTINEL_XYZ"

        def clean():
            return "ok"

        self.assertEqual(
            _module_seam_users({"probe": probe, "clean": clean}, self.SENTINEL),
            frozenset({"probe"}),
        )


if __name__ == "__main__":
    unittest.main()
