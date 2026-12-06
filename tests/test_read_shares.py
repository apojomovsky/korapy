"""The pass's per-project read allowance (ticket 1142).

With two projects on one host, the second project in every pass is
starved of GitHub reads: the first project's sync spends the whole
pass allowance and every later read fails. The pass now divides its
read allowance between registered projects by their `[resources]`
weight (with a floor, borrowing idle projects' shares), processes
projects in a stated order (starved-first), and records per-project
read starvation for the doctor row.

Offline: fake trackers spend from `RestBudget` slices, the
starvation state lives under temp dirs, no network, no real state.
"""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from korapy import board, doctor, drive, needsyou, projects, starve, trackers
from korapy import settings
from korapy import tracker as iface

from tests.test_tracker import FakeTracker, reading

from tests.test_drive import driven_for, hermetic_pass, project_named, stored


class SpendingTracker(FakeTracker):
    """A fake tracker whose sync spends REST calls from a `RestBudget`.

    `spend` REST calls run through the slice before the feed answers,
    so an exhausted slice raises `RestBudgetSpent` mid-sync exactly
    like a production runner past its share.
    """

    def __init__(self, items, budget, spend):
        super().__init__(items)
        self._budget = budget
        self._spend = spend

    def changes(self, repo, cursor):
        run = self._budget.wrap(lambda args: "{}")
        for _ in range(self._spend):
            run(["api", f"repos/{repo}/issues"])
        return super().changes(repo, cursor)


def registered(*names, weights=None):
    """Registered projects with the given `[resources]` weights."""
    found = []
    for name in names:
        table = None
        if weights is not None and name in weights:
            table = {"weight": weights[name]}
        found.append(
            projects.Project(
                name=name,
                unit_prefix=name + "-agent-",
                root=os.path.join(tempfile.gettempdir(), "korapy-read-shares", name),
                resources=table,
            )
        )
    return found


class ReadAllowanceSharesTest(unittest.TestCase):
    def test_equal_weights_split_the_total(self):
        self.assertEqual(
            drive.read_allowance_shares({"blue": 1, "red": 1}, 300),
            {"blue": 150, "red": 150},
        )

    def test_shares_follow_weights(self):
        self.assertEqual(
            drive.read_allowance_shares({"blue": 3, "red": 1}, 300),
            {"blue": 220, "red": 80},
        )

    def test_floor_holds_for_a_light_project(self):
        shares = drive.read_allowance_shares({"big": 100, "small": 1}, 300)
        self.assertGreaterEqual(shares["small"], drive.READ_SHARE_FLOOR)
        self.assertEqual(sum(shares.values()), 300)

    def test_zero_weight_keeps_only_the_floor(self):
        shares = drive.read_allowance_shares({"blue": 1, "red": 0}, 100)
        self.assertEqual(shares["red"], drive.READ_SHARE_FLOOR)
        self.assertEqual(shares["blue"], 100 - drive.READ_SHARE_FLOOR)

    def test_single_project_takes_the_total(self):
        self.assertEqual(drive.read_allowance_shares({"blue": 2}, 300), {"blue": 300})

    def test_remainder_breaks_ties_by_name(self):
        shares = drive.read_allowance_shares({"b": 1, "a": 1, "c": 1}, 100)
        self.assertEqual(shares, {"a": 34, "b": 33, "c": 33})

    def test_no_active_project_reads_as_no_shares(self):
        self.assertEqual(drive.read_allowance_shares({}, 300), {})

    def test_oversubscribed_total_still_gives_every_floor(self):
        shares = drive.read_allowance_shares({"blue": 1, "red": 1}, 5)
        self.assertEqual(shares["blue"], drive.READ_SHARE_FLOOR)
        self.assertEqual(shares["red"], drive.READ_SHARE_FLOOR)

    def test_unusable_inputs_raise(self):
        for total in (0, -3, True, "300", 1.5):
            with self.subTest(total=total):
                with self.assertRaises(ValueError):
                    drive.read_allowance_shares({"blue": 1}, total)
        for weight in (-1, True, "x", float("nan"), float("inf")):
            with self.subTest(weight=weight):
                with self.assertRaises(ValueError):
                    drive.read_allowance_shares({"blue": weight}, 300)

    def test_shares_use_the_fleet_weight(self):
        found = registered("blue", "red", weights={"blue": 3, "red": 1})
        weights = {project.name: projects.weight_of(project) for project in found}
        self.assertEqual(weights, {"blue": 3, "red": 1})
        self.assertEqual(drive.read_allowance_shares(weights, 300), {"blue": 220, "red": 80})


class ProjectWeightTest(unittest.TestCase):
    def test_weight_defaults_to_one(self):
        (project,) = registered("blue")
        self.assertEqual(projects.weight_of(project), 1)

    def test_weight_reads_the_resources_table(self):
        (project,) = registered("blue", weights={"blue": 2.5})
        self.assertEqual(projects.weight_of(project), 2.5)


class OrderedProjectsTest(unittest.TestCase):
    def test_missing_positions_keep_the_given_sequence(self):
        self.assertEqual(drive.ordered_projects(["red", "blue"]), ["red", "blue"])
        self.assertEqual(drive.ordered_projects(["red", "blue"], orders={}), ["red", "blue"])

    def test_ties_keep_the_given_sequence(self):
        self.assertEqual(
            drive.ordered_projects(["red", "blue"], orders={"red": 0, "blue": 0}),
            ["red", "blue"],
        )

    def test_zero_positions_keep_the_registration_order(self):
        self.assertEqual(
            drive.ordered_projects(
                ["blue", "red"],
                orders={"blue": drive.DEFAULT_SYNC_ORDER, "red": drive.DEFAULT_SYNC_ORDER},
            ),
            ["blue", "red"],
        )

    def test_stated_order_wins_over_names(self):
        self.assertEqual(
            drive.ordered_projects(["blue", "red"], orders={"blue": 1, "red": 0}),
            ["red", "blue"],
        )

    def test_starved_first_keeps_the_record_order(self):
        self.assertEqual(
            drive.ordered_projects(["a", "b", "c"], starved_first=["c"]), ["c", "a", "b"]
        )
        self.assertEqual(
            drive.ordered_projects(["a", "b", "c"], starved_first=["c", "a"]),
            ["c", "a", "b"],
        )

    def test_starved_first_dedupes_and_ignores_unknown(self):
        self.assertEqual(
            drive.ordered_projects(["a", "b"], starved_first=["b", "b", "zzz"]),
            ["b", "a"],
        )

    def test_repeated_starvation_alternates_who_runs_first(self):
        first = drive.ordered_projects(["a", "b"], starved_first=["b", "a"])
        self.assertEqual(first, ["b", "a"])
        second = drive.ordered_projects(["a", "b"], starved_first=["a", "b"])
        self.assertEqual(second, ["a", "b"])

    def test_unknown_names_are_ignored(self):
        self.assertEqual(
            drive.ordered_projects(["blue", "red"], orders={"zzz": -5}, starved_first=["zzz"]),
            ["blue", "red"],
        )

    def test_unusable_orders_raise(self):
        for orders in ({"blue": True}, {"blue": "x"}, {"blue": float("nan")}):
            with self.subTest(orders=orders):
                with self.assertRaises(ValueError):
                    drive.ordered_projects(["blue"], orders=orders)

    def test_sync_order_for_reads_the_project_setting(self):
        found = registered("blue", "red")

        def load(root):
            if root.endswith("blue"):
                return {"drive.sync_order": 2}
            raise settings.SettingsError("broken")

        with mock.patch.object(settings, "load", side_effect=load):
            self.assertEqual(drive.sync_order_for(found), {"blue": 2})

    def test_bare_string_starved_first_raises(self):
        with self.assertRaises(ValueError):
            drive.ordered_projects(["blue"], starved_first="blue")


class StarvedFirstNamesTest(unittest.TestCase):
    """The record reader hands the starved set already rotated.

    The record keeps the order the projects starved in (the pass's
    serve order); the reader moves the first-served last, so
    consecutive passes that starve the same set alternate who runs
    first instead of repeating the same loser by position.
    """

    def read(self, payload):
        with tempfile.TemporaryDirectory(prefix="korapy-starved-names-") as tmp:
            path = os.path.join(tmp, "read-starvation.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            return drive._starved_first_names(path)

    def test_missing_file_reads_as_none(self):
        with tempfile.TemporaryDirectory(prefix="korapy-starved-names-") as tmp:
            self.assertEqual(drive._starved_first_names(os.path.join(tmp, "missing.json")), [])

    def test_record_order_rotates_first_served_last(self):
        payload = {
            "passes": 3,
            "starved": {
                "blue": {"consecutive": 2, "repos": 1, "at": 2000.0},
                "red": {"consecutive": 2, "repos": 2, "at": 2000.0},
            },
        }
        self.assertEqual(self.read(payload), ["red", "blue"])

    def test_single_starved_project_is_unchanged(self):
        payload = {
            "passes": 3,
            "starved": {"blue": {"consecutive": 1, "repos": 1, "at": 2000.0}},
        }
        self.assertEqual(self.read(payload), ["blue"])

    def test_unusable_records_read_as_none(self):
        for payload in ({"starved": ["blue"]}, {"starved": "blue"}, [1, 2]):
            with self.subTest(payload=payload):
                self.assertEqual(self.read(payload), [])


class LoopShareCollapseTest(unittest.TestCase):
    """The shared bucket's loop-share refusal reads as share starvation.

    A pass whose bucket sits at the agent reserve fails every later
    read with the pacer refusal while the project's own slice still
    holds calls: those lines collapse like a spent slice instead of
    failing the repo, and record the project as starved.
    """

    refusal = (
        "acme/api: tracker unreachable: loop share exhausted (1 points "
        "would dip into the 30-point reserve kept for agent calls; "
        "shortfall 1 points, refill needs 1s); retry next pass"
    )

    def test_loop_share_collapses_without_slice_exhaustion(self):
        budget = trackers.RestBudget(150, project="red")
        kept, spent = drive._without_share_spent([self.refusal], budget)
        self.assertEqual(kept, [])
        self.assertTrue(spent)
        self.assertFalse(budget.exhausted)

    def test_loop_share_collapses_beside_genuine_lines(self):
        budget = trackers.RestBudget(150, project="red")
        kept, spent = drive._without_share_spent(
            [self.refusal, "acme/api: connection refused"], budget
        )
        self.assertEqual(kept, ["acme/api: connection refused"])
        self.assertTrue(spent)

    def test_loop_share_stays_genuine_without_a_slice(self):
        kept, spent = drive._without_share_spent([self.refusal], None)
        self.assertEqual(kept, [self.refusal])
        self.assertFalse(spent)

    def test_slice_marker_still_needs_an_exhausted_slice(self):
        budget = trackers.RestBudget(150, project="red")
        line = "acme/api: rest budget spent (cap 150 call(s))"
        kept, spent = drive._without_share_spent([line], budget)
        self.assertEqual(kept, [line])
        self.assertFalse(spent)


class SyncAllProjectsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-read-shares-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def sync(self, items, driven, budgets, order, starved, budget_skipped=None):
        store = stored(self.db, [(repo, number, "open") for repo, number in items])
        self.addCleanup(store.close)

        def factory(repo, budgets=budgets):
            for project, repos in driven.items():
                if repo in repos:
                    budget = budgets[project]
                    spend = 5 if project == "blue" else 1
                    return SpendingTracker(
                        [
                            reading(
                                repo=repo,
                                number=number,
                                updated_at=2000.0,
                            )
                            for r, number in items
                            if r == repo
                        ],
                        budget,
                        spend,
                    )
            raise KeyError(repo)

        return drive.sync_all(
            store,
            factory,
            operators=["alice"],
            now=2000.0,
            driven=driven,
            project_order=order,
            project_budgets=budgets,
            starved=starved,
            budget_skipped=budget_skipped,
        )

    def test_second_project_gets_its_floor(self):
        driven = {"blue": frozenset({"acme/app"}), "red": frozenset({"acme/api"})}
        budgets = {
            "blue": trackers.RestBudget(4, project="blue"),
            "red": trackers.RestBudget(4, project="red"),
        }
        starved = {}
        result = self.sync(
            [("acme/app", 7), ("acme/api", 2)], driven, budgets, ["blue", "red"], starved
        )
        seen = result[0]
        self.assertEqual(seen, 1)
        self.assertEqual(starved, {"blue": 1})
        self.assertNotIn("acme/app", result[9])

    def test_fair_slices_sync_both_projects(self):
        driven = {"blue": frozenset({"acme/app"}), "red": frozenset({"acme/api"})}
        budgets = {
            "blue": trackers.RestBudget(5, project="blue"),
            "red": trackers.RestBudget(5, project="red"),
        }
        starved = {}
        result = self.sync(
            [("acme/app", 7), ("acme/api", 2)], driven, budgets, ["blue", "red"], starved
        )
        self.assertEqual(result[0], 2)
        self.assertEqual(starved, {})
        self.assertEqual(result[1], [])

    def test_starved_project_marks_remaining_repos_failed(self):
        driven = {
            "blue": frozenset({"acme/app", "acme/extra"}),
            "red": frozenset({"acme/api"}),
        }
        budgets = {
            "blue": trackers.RestBudget(1, project="blue"),
            "red": trackers.RestBudget(10, project="red"),
        }
        starved = {}
        budget_skipped: set = set()
        result = self.sync(
            [("acme/app", 7), ("acme/extra", 8), ("acme/api", 2)],
            driven,
            budgets,
            ["blue", "red"],
            starved,
            budget_skipped,
        )
        seen, errors = result[0], result[1]
        self.assertEqual(seen, 1)
        self.assertEqual(errors, [])
        self.assertEqual(starved, {"blue": 2})
        # A slice-skipped repo never synced, so its rows are unverified
        # like a rest-budget skip; the repo that spent the slice
        # mid-sync ran, so it stays verified.
        self.assertEqual(result[9], ("acme/extra",))
        self.assertEqual(budget_skipped, {"acme/extra"})
        self.assertNotIn("acme/app", result[9])

    def test_slice_skipped_claim_names_the_spent_budget(self):
        driven = {
            "blue": frozenset({"acme/app", "acme/extra"}),
            "red": frozenset({"acme/api"}),
        }
        budgets = {
            "blue": trackers.RestBudget(1, project="blue"),
            "red": trackers.RestBudget(10, project="red"),
        }
        items = [("acme/app", 7), ("acme/extra", 8), ("acme/api", 2)]
        store = stored(self.db, [(repo, number, "open") for repo, number in items])
        self.addCleanup(store.close)
        store.claim("acme/extra", 8, "drive-host-1-12000-acme--extra-8", "host-1", now=1000.0)

        def factory(repo, budgets=budgets):
            for project, repos in driven.items():
                if repo in repos:
                    budget = budgets[project]
                    spend = 5 if project == "blue" else 1
                    return SpendingTracker(
                        [
                            reading(repo=r, number=number, updated_at=2000.0)
                            for r, number in items
                            if r == repo
                        ],
                        budget,
                        spend,
                    )
            raise KeyError(repo)

        starved = {}
        budget_skipped: set = set()
        result = drive.sync_all(
            store,
            factory,
            operators=["alice"],
            now=2000.0,
            driven=driven,
            project_order=["blue", "red"],
            project_budgets=budgets,
            starved=starved,
            budget_skipped=budget_skipped,
        )
        self.assertEqual(result[9], ("acme/extra",))
        out = io.StringIO()
        released = drive.release_orphans(
            store,
            now=2000.0,
            gone_s=3600.0,
            present_agents=frozenset(),
            live_units=frozenset(),
            out=out,
            sync_failed_repos=set(result[9]),
            budget_skipped_repos=budget_skipped,
        )
        self.assertEqual(released, 0)
        self.assertIn(
            "orphan recovery refused acme/extra: rest budget spent, claims kept",
            out.getvalue(),
        )
        self.assertNotIn("sync failed", out.getvalue())

    def test_genuine_errors_still_fail_without_exhaustion(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)

        class Broken(FakeTracker):
            def changes(self, repo, cursor):
                raise iface.TrackerError("connection refused")

        budgets = {"blue": trackers.RestBudget(10, project="blue")}
        starved = {}
        result = drive.sync_all(
            store,
            lambda repo: Broken([]),
            operators=["alice"],
            now=2000.0,
            driven={"blue": frozenset({"acme/app"})},
            project_order=["blue"],
            project_budgets=budgets,
            starved=starved,
        )
        self.assertEqual(result[0], 0)
        self.assertEqual(len(result[1]), 1)
        self.assertIn("connection refused", result[1][0])
        self.assertEqual(result[9], ("acme/app",))
        self.assertEqual(starved, {})

    def test_global_budget_break_still_wins(self):
        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        budget = trackers.RestBudget(1)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app/issues"])
        result = drive.sync_all(
            store,
            lambda repo: FakeTracker([reading(repo=repo, number=7, updated_at=2000.0)]),
            operators=["alice"],
            now=2000.0,
            rest_budget=budget,
            driven={"blue": frozenset({"acme/app"})},
            project_order=["blue"],
            project_budgets={"blue": trackers.RestBudget(10, project="blue")},
            starved={},
        )
        self.assertEqual(result[0], 0)
        self.assertEqual(result[1], [])

    def test_bucket_refusal_records_the_victim_with_slice_intact(self):
        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        refusal = (
            "tracker unreachable: loop share exhausted (1 points would dip "
            "into the 30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )

        class BucketEmpty(FakeTracker):
            def changes(self, repo, cursor):
                raise iface.TrackerError(refusal)

        driven = {"blue": frozenset({"acme/app"}), "red": frozenset({"acme/api"})}
        budgets = {
            "blue": trackers.RestBudget(150, project="blue"),
            "red": trackers.RestBudget(150, project="red"),
        }

        def factory(repo):
            if repo == "acme/app":
                return FakeTracker([reading(repo=repo, number=7, updated_at=2000.0)])
            return BucketEmpty([reading(repo=repo, number=2, updated_at=2000.0)])

        starved = {}
        result = drive.sync_all(
            store,
            factory,
            operators=["alice"],
            now=2000.0,
            driven=driven,
            project_order=["blue", "red"],
            project_budgets=budgets,
            starved=starved,
        )
        self.assertEqual(result[0], 1)
        self.assertEqual(result[1], [])
        self.assertEqual(result[9], ())
        self.assertEqual(starved, {"red": 1})
        self.assertFalse(budgets["red"].exhausted)


class PassSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-read-shares-pass-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.state = os.path.join(self.tmp.name, "read-starvation.json")

    def claiming(self, order, budgets, spends):
        from tests.test_tracker import reading as make_reading

        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)

        def factory(repo):
            if repo == "acme/app":
                budget, spend = budgets["blue"], spends["blue"]
            else:
                budget, spend = budgets["red"], spends["red"]
            return SpendingTracker(
                [make_reading(repo=repo, number=7 if repo == "acme/app" else 2, updated_at=2000.0)],
                budget,
                spend,
            )

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=(),
            tracker_factory=factory,
            now=2000.0,
            driven={
                "blue": frozenset({"acme/app"}),
                "red": frozenset({"acme/api"}),
            },
            project_order=order,
            project_budgets=budgets,
            read_starvation_path=self.state,
        )
        return code, out.getvalue(), err.getvalue()

    def test_starved_project_prints_one_line(self):
        budgets = {
            "blue": trackers.RestBudget(1, project="blue"),
            "red": trackers.RestBudget(10, project="red"),
        }
        code, out, err = self.claiming(["blue", "red"], budgets, {"blue": 5, "red": 1})
        lines = [line for line in err.splitlines() if "starved of GitHub reads" in line]
        self.assertEqual(len(lines), 1, err)
        self.assertIn("project blue starved of GitHub reads", lines[0])
        self.assertNotIn("rest budget spent", err)
        self.assertNotIn("orphan recovery refused", out)
        self.assertNotIn("finished holder capture refused", err)
        self.assertNotIn("stuck handling refused", out)
        with open(self.state, encoding="utf-8") as handle:
            recorded = json.load(handle)
        self.assertEqual(recorded["starved"]["blue"]["consecutive"], 1)

    def test_bucket_starved_project_prints_one_line(self):
        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        refusal = (
            "tracker unreachable: loop share exhausted (1 points would dip "
            "into the 30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )

        class BucketEmpty(FakeTracker):
            def changes(self, repo, cursor):
                raise iface.TrackerError(refusal)

        def factory(repo):
            if repo == "acme/app":
                return FakeTracker([reading(repo=repo, number=7, updated_at=2000.0)])
            return BucketEmpty([reading(repo=repo, number=2, updated_at=2000.0)])

        budgets = {
            "blue": trackers.RestBudget(150, project="blue"),
            "red": trackers.RestBudget(150, project="red"),
        }
        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=(),
            tracker_factory=factory,
            now=2000.0,
            driven={
                "blue": frozenset({"acme/app"}),
                "red": frozenset({"acme/api"}),
            },
            project_order=["blue", "red"],
            project_budgets=budgets,
            read_starvation_path=self.state,
        )
        text = err.getvalue()
        self.assertNotIn("loop share exhausted", text)
        lines = [line for line in text.splitlines() if "starved of GitHub reads" in line]
        self.assertEqual(len(lines), 1, text)
        self.assertIn("project red starved of GitHub reads", lines[0])
        self.assertNotIn("orphan recovery refused", out.getvalue())
        self.assertNotIn("finished holder capture refused", text)
        self.assertNotIn("stuck handling refused", out.getvalue())
        with open(self.state, encoding="utf-8") as handle:
            recorded = json.load(handle)
        self.assertEqual(recorded["starved"]["red"]["consecutive"], 1)

    def test_starvation_counts_consecutive_passes(self):
        budgets = {
            "blue": trackers.RestBudget(1, project="blue"),
            "red": trackers.RestBudget(10, project="red"),
        }
        _code, _out, first_err = self.claiming(["red", "blue"], budgets, {"blue": 5, "red": 1})
        self.assertIn("korapy drive: sync order: red, blue", first_err)
        budgets = {
            "blue": trackers.RestBudget(1, project="blue"),
            "red": trackers.RestBudget(10, project="red"),
        }
        _code, _out, err = self.claiming(["red", "blue"], budgets, {"blue": 5, "red": 1})
        with open(self.state, encoding="utf-8") as handle:
            recorded = json.load(handle)
        self.assertEqual(recorded["starved"]["blue"]["consecutive"], 2)
        self.assertIn("korapy drive: sync order: blue, red", err)

    def test_plan_shows_the_sync_order(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=(),
            now=2000.0,
            driven={"blue": frozenset({"acme/app"})},
            project_order=["blue"],
            read_starvation_path=self.state,
        )
        self.assertIn("korapy drive: sync order: blue", err.getvalue())

    def test_plan_hides_the_order_without_an_explicit_order(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=(),
            now=2000.0,
            driven={"blue": frozenset({"acme/app"})},
        )
        self.assertNotIn("sync order", err.getvalue())

    def test_plan_json_carries_no_order_line(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=(),
            now=2000.0,
            driven={"blue": frozenset({"acme/app"})},
            project_order=["blue"],
            as_json=True,
        )
        json.loads(out.getvalue())
        self.assertNotIn("sync order", out.getvalue())


class ReadStarvationStateTest(unittest.TestCase):
    def test_first_starvation_opens_counts_at_one(self):
        state = starve.update_read_starvation(None, {"blue": 2}, passes=3, at=2000.0)
        self.assertEqual(state["passes"], 3)
        self.assertEqual(
            state["starved"]["blue"],
            {"consecutive": 1, "repos": 2, "at": 2000.0},
        )

    def test_repeated_starvation_increments_and_clears_recovery(self):
        previous = {
            "passes": 3,
            "starved": {
                "blue": {"consecutive": 1, "repos": 2, "at": 1000.0},
                "red": {"consecutive": 2, "repos": 1, "at": 1000.0},
            },
        }
        state = starve.update_read_starvation(previous, {"blue": 1}, passes=3, at=2000.0)
        self.assertEqual(state["starved"]["blue"]["consecutive"], 2)
        self.assertNotIn("red", state["starved"])
        cleared = starve.update_read_starvation(state, {}, passes=3, at=3000.0)
        self.assertEqual(cleared["starved"], {})

    def test_unusable_previous_state_starts_over(self):
        for previous in (None, [], {"starved": []}, {"starved": {"blue": {}}}):
            with self.subTest(previous=previous):
                state = starve.update_read_starvation(previous, {"blue": 1}, passes=3, at=2000.0)
                self.assertEqual(state["starved"]["blue"]["consecutive"], 1)


class DoctorReadStarvationTest(unittest.TestCase):
    def view(self, projects, passes=3):
        return {"passes": passes, "starved": projects}

    def entry(self, consecutive, repos=1):
        return {"consecutive": consecutive, "repos": repos, "at": 2000.0}

    def test_quiet_below_threshold(self):
        self.assertEqual(
            doctor.check_read_starvation(self.view({"blue": self.entry(2)})),
            [],
        )

    def test_names_starved_projects_at_threshold(self):
        rows = doctor.check_read_starvation(
            self.view({"red": self.entry(5), "blue": self.entry(3)})
        )
        self.assertEqual([row.name for row in rows], ["read-starvation"] * 2)
        self.assertTrue(all(row.status == "fail" for row in rows))
        self.assertIn("blue", rows[0].detail)
        self.assertIn("red", rows[1].detail)
        self.assertIn("3 consecutive passes", rows[0].detail)
        self.assertIn("rest_max_calls", rows[0].fix)

    def test_none_view_reads_as_no_row(self):
        self.assertEqual(doctor.check_read_starvation(None), [])

    def test_malformed_entries_fail_closed(self):
        for starved in ({"blue": []}, {"blue": {"consecutive": "3"}}, {"blue": {"consecutive": 3}}):
            with self.subTest(starved=starved):
                rows = doctor.check_read_starvation({"passes": 3, "starved": starved})
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].status, "fail")
                self.assertIn("unknown", rows[0].detail)

    def test_error_view_fails_naming_the_cause(self):
        rows = doctor.check_read_starvation({"error": "boom"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "fail")
        self.assertIn("boom", rows[0].detail)

    def test_missing_file_reads_as_no_view(self):
        with tempfile.TemporaryDirectory(prefix="korapy-read-doctor-") as tmp:
            self.assertIsNone(
                doctor.load_read_starvation_view(os.path.join(tmp, "read-starvation.json"))
            )

    def test_corrupt_file_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="korapy-read-doctor-") as tmp:
            path = os.path.join(tmp, "read-starvation.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            view = doctor.load_read_starvation_view(path)
            self.assertIsNotNone(view)
            assert view is not None
            self.assertIn("error", view)
            rows = doctor.check_read_starvation(view)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, "fail")

    def test_roundtrip_through_the_state_file(self):
        with tempfile.TemporaryDirectory(prefix="korapy-read-doctor-") as tmp:
            path = os.path.join(tmp, "read-starvation.json")
            state = starve.update_read_starvation(None, {"blue": 2}, passes=3, at=2000.0)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            view = doctor.load_read_starvation_view(path)
            rows = doctor.check_read_starvation(view)
            self.assertEqual(rows, [])
            state = starve.update_read_starvation(state, {"blue": 1}, passes=3, at=3000.0)
            state = starve.update_read_starvation(state, {"blue": 1}, passes=3, at=4000.0)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            rows = doctor.check_read_starvation(doctor.load_read_starvation_view(path))
            self.assertEqual(len(rows), 1)
            self.assertIn("blue", rows[0].detail)

    def test_failing_rows_reach_needs_you(self):
        rows = doctor.check_read_starvation(self.view({"blue": self.entry(3)}))
        view = [
            {"name": row.name, "status": row.status, "detail": row.detail, "fix": row.fix}
            for row in rows
        ]
        failing = needsyou.doctor_failing(view)
        self.assertEqual(len(failing), 1)


class PacerStarvationStateTest(unittest.TestCase):
    def test_first_stall_opens_count_at_one(self):
        state = starve.update_pacer_starvation(None, True, passes=3, at=2000.0)
        self.assertEqual(state["passes"], 3)
        self.assertEqual(
            state["starved"]["pacer"],
            {"consecutive": 1, "at": 2000.0},
        )

    def test_repeated_stall_increments_and_clean_pass_clears(self):
        previous = {
            "passes": 3,
            "starved": {"pacer": {"consecutive": 1, "at": 1000.0}},
        }
        state = starve.update_pacer_starvation(previous, True, passes=3, at=2000.0)
        self.assertEqual(state["starved"]["pacer"]["consecutive"], 2)
        cleared = starve.update_pacer_starvation(state, False, passes=3, at=3000.0)
        self.assertEqual(cleared["starved"], {})

    def test_unusable_previous_state_starts_over(self):
        for previous in (None, [], {"starved": []}, {"starved": {"pacer": []}}):
            with self.subTest(previous=previous):
                state = starve.update_pacer_starvation(previous, True, passes=3, at=2000.0)
                self.assertEqual(state["starved"]["pacer"]["consecutive"], 1)

    def test_record_roundtrip_through_drive_helper(self):
        with tempfile.TemporaryDirectory(prefix="korapy-pacer-record-") as tmp:
            path = os.path.join(tmp, "pacer-starvation.json")
            drive._record_pacer_starvation(path, True, now=2000.0, passes=3, err=io.StringIO())
            with open(path, encoding="utf-8") as handle:
                first = json.load(handle)
            self.assertEqual(first["starved"]["pacer"]["consecutive"], 1)
            drive._record_pacer_starvation(path, True, now=3000.0, passes=3, err=io.StringIO())
            with open(path, encoding="utf-8") as handle:
                second = json.load(handle)
            self.assertEqual(second["starved"]["pacer"]["consecutive"], 2)
            drive._record_pacer_starvation(path, False, now=4000.0, passes=3, err=io.StringIO())
            self.assertFalse(os.path.exists(path))

    def test_none_path_records_nothing(self):
        drive._record_pacer_starvation(None, True, now=2000.0, passes=3, err=io.StringIO())


class DoctorPacerStarvationTest(unittest.TestCase):
    def view(self, consecutive=None, passes=3):
        starved = {} if consecutive is None else {"pacer": {"consecutive": consecutive}}
        return {"passes": passes, "starved": starved}

    def test_quiet_below_threshold(self):
        self.assertEqual(doctor.check_pacer_starvation(self.view(2)), [])

    def test_quiet_without_a_reading(self):
        self.assertEqual(doctor.check_pacer_starvation(None), [])
        self.assertEqual(doctor.check_pacer_starvation(self.view(None)), [])

    def test_names_stalled_passes_at_threshold(self):
        rows = doctor.check_pacer_starvation(self.view(3))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].name, "pacer-starvation")
        self.assertEqual(rows[0].status, "fail")
        self.assertIn("3 consecutive passes", rows[0].detail)
        self.assertIn("github.bucket_capacity", rows[0].fix)

    def test_malformed_entries_fail_closed(self):
        for starved in ({"pacer": []}, {"pacer": {"consecutive": "3"}}):
            with self.subTest(starved=starved):
                rows = doctor.check_pacer_starvation({"passes": 3, "starved": starved})
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].status, "fail")
                self.assertIn("unknown", rows[0].detail)

    def test_error_view_fails_naming_the_cause(self):
        rows = doctor.check_pacer_starvation({"error": "boom"})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "fail")
        self.assertIn("boom", rows[0].detail)

    def test_missing_file_reads_as_no_view(self):
        with tempfile.TemporaryDirectory(prefix="korapy-pacer-doctor-") as tmp:
            self.assertIsNone(
                doctor.load_pacer_starvation_view(os.path.join(tmp, "pacer-starvation.json"))
            )

    def test_corrupt_file_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="korapy-pacer-doctor-") as tmp:
            path = os.path.join(tmp, "pacer-starvation.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            view = doctor.load_pacer_starvation_view(path)
            self.assertIsNotNone(view)
            assert view is not None
            self.assertIn("error", view)
            rows = doctor.check_pacer_starvation(view)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].status, "fail")

    def test_roundtrip_through_the_state_file(self):
        with tempfile.TemporaryDirectory(prefix="korapy-pacer-doctor-") as tmp:
            path = os.path.join(tmp, "pacer-starvation.json")
            state = starve.update_pacer_starvation(None, True, passes=3, at=2000.0)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            view = doctor.load_pacer_starvation_view(path)
            self.assertEqual(doctor.check_pacer_starvation(view), [])
            state = starve.update_pacer_starvation(state, True, passes=3, at=3000.0)
            state = starve.update_pacer_starvation(state, True, passes=3, at=4000.0)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            rows = doctor.check_pacer_starvation(doctor.load_pacer_starvation_view(path))
            self.assertEqual(len(rows), 1)
            self.assertIn("3 consecutive passes", rows[0].detail)

    def test_failing_rows_reach_needs_you(self):
        rows = doctor.check_pacer_starvation(self.view(3))
        view = [
            {"name": row.name, "status": row.status, "detail": row.detail, "fix": row.fix}
            for row in rows
        ]
        failing = needsyou.doctor_failing(view)
        self.assertEqual(len(failing), 1)


class SyncAllPacerTest(unittest.TestCase):
    """`sync_all` records every repo the shared bucket refuses, once each."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pacer-sync-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def stored(self, *repos):
        store = stored(self.db, [(repo, 7, "open") for repo in repos])
        self.addCleanup(store.close)
        return store

    def refusal(self):
        return (
            "tracker unreachable: loop share exhausted (1 points would dip "
            "into the 30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )

    def test_two_refused_repos_both_recorded(self):
        from korapy import tracker as iface

        store = self.stored("acme/app", "acme/api")
        refusal = self.refusal()

        class BucketEmpty(FakeTracker):
            def changes(self, repo, cursor):
                raise iface.TrackerError(refusal)

        hits: list = []
        drive.sync_all(
            store,
            lambda repo: BucketEmpty(),
            operators=[],
            now=2000.0,
            pacer_starved=hits,
        )
        self.assertEqual(hits, ["acme/api", "acme/app"])

    def test_feed_and_schema_refusals_dedupe_to_one_hit(self):
        from korapy import tracker as iface

        store = self.stored("acme/app")
        refusal = self.refusal()

        class BoardBucketEmpty(FakeTracker):
            board_poll_pages = 5

            def board_schema(self):
                raise iface.TrackerError(refusal)

            def poll(self, *args, **kwargs):
                raise AssertionError("the poll never runs past a refused schema")

            def changes(self, repo, cursor):
                raise iface.TrackerError(refusal)

        hits: list = []
        drive.sync_all(
            store,
            lambda repo: BoardBucketEmpty(),
            operators=[],
            now=2000.0,
            pacer_starved=hits,
        )
        self.assertEqual(hits, ["acme/app"])

    def test_board_poll_refusal_records_the_stall(self):
        from korapy import sync as sync_module
        from korapy import tracker as iface

        store = self.stored("acme/app")
        refusal = self.refusal()

        class BoardTracker(FakeTracker):
            board_poll_pages = 5

            def board_schema(self):
                return object()

            def poll(self, *args, **kwargs):
                raise AssertionError("the poll runs inside sync_board_repo")

        board_error = sync_module.SyncResult(0, None, (f"acme/app: {iface.TrackerError(refusal)}",))
        hits: list = []
        with (
            mock.patch.object(sync_module, "cached_board_schema", return_value=object()),
            mock.patch.object(sync_module, "sync_board_repo", return_value=board_error),
        ):
            drive.sync_all(
                store,
                lambda repo: BoardTracker([reading(repo=repo, number=7, updated_at=2000.0)]),
                operators=[],
                now=2000.0,
                pacer_starved=hits,
            )
        self.assertEqual(hits, ["acme/app"])


class BucketGateTest(unittest.TestCase):
    def test_fitting_bucket_needs_no_fix_line(self):
        self.assertIsNone(
            drive.check_bucket_fits_allowance(capacity=330, allowance=300, reserve=30)
        )
        self.assertIsNone(
            drive.check_bucket_fits_allowance(capacity=500, allowance=300, reserve=30)
        )

    def test_small_bucket_names_both_settings_and_the_minimum(self):
        fix = drive.check_bucket_fits_allowance(capacity=120, allowance=300, reserve=30)
        self.assertIsNotNone(fix)
        assert fix is not None
        self.assertIn("github.bucket_capacity", fix)
        self.assertIn("120", fix)
        self.assertIn("drive.rest_max_calls", fix)
        self.assertIn("330", fix)


class DriveBucketSummaryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-pacer-drive-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.state = os.path.join(self.tmp.name, "pacer-starvation.json")

    def test_pass_prints_bucket_start_and_end_levels(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=(),
            tracker_factory=lambda repo: FakeTracker(
                [reading(repo=repo, number=7, updated_at=2000.0)]
            ),
            now=2000.0,
            pacer_starvation_path=self.state,
        )
        lines = [line for line in err.getvalue().splitlines() if "bucket " in line]
        self.assertEqual(len(lines), 2, err.getvalue())
        self.assertTrue(lines[0].startswith("korapy drive: bucket start "))
        self.assertTrue(lines[1].startswith("korapy drive: bucket end "))
        # A clean pass records no pacer stall.
        self.assertFalse(os.path.exists(self.state))

    def test_pacer_refusal_records_the_stall_and_prints_a_line(self):
        from korapy import tracker as iface

        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        refusal = (
            "tracker unreachable: loop share exhausted (1 points would dip "
            "into the 30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )

        class BucketEmpty(FakeTracker):
            def changes(self, repo, cursor):
                raise iface.TrackerError(refusal)

        out, err = io.StringIO(), io.StringIO()
        hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=(),
            tracker_factory=lambda repo: BucketEmpty(),
            now=2000.0,
            pacer_starvation_path=self.state,
        )
        text = err.getvalue()
        self.assertIn("ended early at the shared bucket", text)
        self.assertIn("acme/app", text)
        with open(self.state, encoding="utf-8") as handle:
            recorded = json.load(handle)
        self.assertEqual(recorded["starved"]["pacer"]["consecutive"], 1)

    def test_small_bucket_refuses_with_the_fix_line(self):
        from korapy.github import gh as ghmod

        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        seen = []

        def factory(repo):
            seen.append(repo)
            return FakeTracker([reading(repo=repo, number=7, updated_at=2000.0)])

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ghmod, "bucket_capacity", return_value=120):
            code = hermetic_pass(
                store,
                self.lock,
                out,
                err,
                plan=False,
                found=(),
                tracker_factory=factory,
                now=2000.0,
                pacer_starvation_path=self.state,
            )
        self.assertEqual(code, 4)
        self.assertIn("github.bucket_capacity", err.getvalue())
        self.assertIn("drive.rest_max_calls", err.getvalue())
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
