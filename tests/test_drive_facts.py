"""One helper per drive fact: skips, resolved entries, kinds, dead units. Fakes only.

Each fact has one owner: the per-reason skip count lives in
`drivestate`, the shared resolved map is read through
`repomaps.resolved_entries`, the dispatch kinds are spelled in
`admission`, and the dead-unit-listing degradation lives in
`repomaps.degraded_live_units`. The guards parse the source and fail
when a reader grows its own copy; the rest pins what the owners answer.
"""

import ast
import json
import os
import pathlib
import unittest
from unittest import mock

from korapy import (
    admission,
    drive,
    drivestate,
    eligibility,
    ordering,
    repomaps,
    settings,
    timeline,
    units,
)
from korapy import projects as projects_mod
from tests import support

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "korapy"
NOW = 20000.0


def scan(finder):
    """`(file, enclosing function, line)` for every hit of `finder` in the package."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        name = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found.extend((name, func, line) for func, line in finder(tree))
    return found


def walk(tree):
    """`(node, enclosing function name)` for every node."""
    stack = [(tree, "<module>")]
    while stack:
        node, func = stack.pop()
        yield node, func
        inner = node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
        stack.extend((child, inner) for child in ast.iter_child_nodes(node))


def root_indexes(tree):
    """Reads of a `resolved` map keyed by a root: `resolved[x.root]` or `.get(x.root)`."""
    for node, func in walk(tree):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
            value, key = node.value, node.slice
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
        ):
            value, key = node.func.value, node.args[0]
        else:
            continue
        name = ast.unparse(value)
        spelled = ast.unparse(key)
        shared = name == "resolved" or name.endswith("['resolved']")
        if shared and (spelled == "root" or spelled.endswith(".root")):
            yield func, node.lineno


def kind_literals(tree):
    """Literals spelling a whole kind group: all waiting kinds, or exactly the fresh ones."""
    for node, func in walk(tree):
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            parts = node.elts
        elif isinstance(node, ast.Dict):
            parts = node.keys
        else:
            continue
        words = {part.value for part in parts if isinstance(part, ast.Constant)}
        if words >= set(admission.WAITING_KINDS) or words == set(admission.FRESH_KINDS):
            yield func, node.lineno


def skip_code_defaults(tree):
    """Every `<expr>.get("code") or "skip"`-shaped default."""
    for node, func in walk(tree):
        if not isinstance(node, ast.BoolOp) or not isinstance(node.op, ast.Or):
            continue
        last = node.values[-1]
        if (
            isinstance(last, ast.Constant)
            and last.value == "skip"
            and "code" in ast.unparse(node.values[0])
        ):
            yield func, node.lineno


def outage_handlers(tree):
    """`try` blocks reading the orphan inputs that catch `Unreachable` themselves."""
    for node, func in walk(tree):
        if not isinstance(node, ast.Try):
            continue
        body = "\n".join(ast.unparse(part) for part in node.body)
        catches = any(
            handler.type is not None and "Unreachable" in ast.unparse(handler.type)
            for handler in node.handlers
        )
        if catches and ("production_orphan_inputs(" in body or "read(registered" in body):
            yield func, node.lineno


class SkipCountTest(unittest.TestCase):
    EVENTS = [
        {"event": "pass_start", "at": NOW},
        {"event": "skip", "at": NOW, "ticket": "app#1", "code": "quota", "reason": "a"},
        {"event": "skip", "at": NOW, "ticket": "lib#1", "code": "quota", "reason": "b"},
        {"event": "skip", "at": NOW, "ticket": "app#2", "code": 7, "reason": "c"},
        {"event": "skip", "at": NOW, "ticket": "app#3", "code": "7", "reason": "d"},
        {"event": "skip", "at": NOW, "ticket": "app#4", "code": "", "reason": "e"},
        {"event": "skip", "at": NOW, "ticket": "app#5", "code": None, "reason": "f"},
        {"event": "skip", "at": NOW, "ticket": "app#6", "reason": "g"},
        {"event": "start", "at": NOW, "code": "quota"},
    ]
    COUNTS = {"quota": 2, "7": 2, "skip": 3}

    def test_counts_per_reason_with_string_keys(self):
        self.assertEqual(drivestate.skipped_by_reason(self.EVENTS), self.COUNTS)
        self.assertEqual(drivestate.skipped_by_reason([]), {})
        self.assertEqual(drivestate.skipped_by_reason([{"code": "quota"}]), {})

    def test_the_status_view_counts_and_names_waits_the_same_way(self):
        tmp = support.tmp_dir(self, "korapy-drive-facts-").name
        journal = os.path.join(tmp, "journal.jsonl")
        with open(journal, "w", encoding="utf-8") as handle:
            handle.writelines(json.dumps(event) + "\n" for event in self.EVENTS)
        view = drivestate.drive_status(
            now=NOW,
            max_starts=50,
            journal_path=journal,
            pause_path=os.path.join(tmp, "PAUSED"),
            day_path=os.path.join(tmp, "day.json"),
            lock_path=os.path.join(tmp, "drive.lock"),
        )
        self.assertEqual(view["skipped_by_reason"], self.COUNTS)
        self.assertEqual(
            [wait["code"] for wait in view["waits"]],
            ["quota", "quota", "7", "7", "skip", "skip", "skip"],
        )

    def test_the_view_and_both_pass_end_summaries_read_the_one_count(self):
        def calls(tree):
            for node, func in walk(tree):
                if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(
                    "skipped_by_reason"
                ):
                    yield func, node.lineno

        readers = [(name, func) for name, func, _line in scan(calls)]
        self.assertEqual(len([name for name, _ in readers if name == "drive.py"]), 2)
        self.assertIn(("drivestate.py", "drive_status"), readers)

    def test_no_reader_spells_the_default_code_itself(self):
        found = {(name, func) for name, func, _line in scan(skip_code_defaults)}
        self.assertEqual(found, {("drivestate.py", "skip_code")})


class ResolvedEntriesTest(unittest.TestCase):
    def test_only_the_helper_reads_the_shared_map_by_root(self):
        found = {(name, func) for name, func, _line in scan(root_indexes)}
        self.assertEqual(found, {("repomaps.py", "resolved_entries")})

    def test_two_roots_read_their_own_entries_and_a_missing_one_names_itself(self):
        resolved = {"/ops/a": {"app": ("acme/app", [])}, "/ops/b": {}}
        self.assertEqual(repomaps.resolved_entries(resolved, "/ops/a"), {"app": ("acme/app", [])})
        self.assertEqual(repomaps.resolved_entries(resolved, "/ops/b"), {})
        with self.assertRaisesRegex(settings.SettingsError, "/ops/c"):
            repomaps.resolved_entries(resolved, "/ops/c")

    def test_the_pull_index_names_the_second_project_lacking_entries(self):
        registered = [
            projects_mod.Project(name=name, unit_prefix=f"{name}-agent-", root=f"/ops/{name}")
            for name in ("blue", "green")
        ]
        with (
            mock.patch.object(drive.settings, "repo_names", return_value=["app"]),
            mock.patch.object(drive.trackers, "production_trackers", return_value=({}, None)),
        ):
            index_for, problem = drive.production_pull_index(registered, {"/ops/blue": {}})
        self.assertIsNone(index_for)
        self.assertEqual(problem, "project green has no resolved entries")


class DispatchKindsTest(unittest.TestCase):
    def test_every_reader_takes_the_admission_kinds(self):
        self.assertIs(eligibility.KINDS, admission.KINDS)
        self.assertIs(timeline.START_KINDS, admission.KINDS)
        self.assertIs(drive.SUMMARY_KINDS, admission.WAITING_KINDS)
        self.assertEqual(set(ordering.KIND_GROUP), set(admission.KINDS))
        self.assertEqual(set(drive.PAST), set(admission.WAITING_KINDS))

    def test_in_flight_kinds_order_before_fresh_ones(self):
        self.assertEqual(
            ordering.KIND_GROUP, {"resume": 0, "fix": 0, "review": 0, "start": 1, "research": 1}
        )

    def test_no_module_spells_a_kind_group_itself(self):
        found = [(name, func) for name, func, _line in scan(kind_literals)]
        # The two groups admission owns, and `drive.PAST`: the past
        # tense of each waiting kind, whose keys the test above pins.
        self.assertEqual(
            sorted(found),
            [("admission.py", "<module>"), ("admission.py", "<module>"), ("drive.py", "<module>")],
        )


class DegradedLiveUnitsTest(unittest.TestCase):
    def read(self, answer):
        seen = []

        def orphans(registered, **kwargs):
            seen.append((registered, kwargs))
            if isinstance(answer, Exception):
                raise answer
            return {"agent-1"}, answer, 3600.0

        got = repomaps.degraded_live_units(
            ["p"], now=NOW, path="/reg", mapping={"p": {}}, read_orphans=orphans
        )
        self.assertEqual(
            seen, [(["p"], {"now": NOW, "path": "/reg", "git": None, "mapping": {"p": {}}})]
        )
        return got

    def test_a_healthy_read_passes_through(self):
        live = {("acme/app", 7), ("acme/lib", 7)}
        self.assertEqual(self.read(live), (live, None))
        self.assertEqual(self.read(set()), (set(), None))

    def test_a_dead_listing_reads_as_none_live_and_names_the_problem(self):
        dead = units.Unreachable("no bus")
        live, problem = self.read(dead)
        self.assertEqual(live, frozenset())
        self.assertIs(problem, dead)

    def test_bad_settings_never_degrade(self):
        with self.assertRaises(settings.SettingsError):
            self.read(settings.SettingsError("bad registry"))

    def test_only_the_resolver_degrades_a_dead_listing(self):
        # A list, not a set: a second copy inside an allowed function fails.
        found = sorted((name, func) for name, func, _line in scan(outage_handlers))
        # The claiming pass answers an outage differently: it skips
        # orphan recovery and never substitutes an empty live set.
        self.assertEqual(
            found, [("drive.py", "_launching_pass_body"), ("repomaps.py", "degraded_live_units")]
        )


if __name__ == "__main__":
    unittest.main()
