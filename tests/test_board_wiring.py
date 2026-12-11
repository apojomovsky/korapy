"""Board-variant wiring: sync, mirror and drive through one factory.

Fakes only: ``FakeBoardTracker`` (a ``FakeTracker`` with a scripted
board side) stands in for board repos, and one leg runs the real
``BoardBackedTracker`` over canned GraphQL/REST payloads. No network,
no subprocess, no real state dir.
"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import board, drive, mirror, mirrorcli, sync, syncli, tracker
from korapy import trackers
from korapy.github.board import BoardSchema
from tests.test_board_reader import (
    BoardFakeRun,
    config,
    full_schema_fields,
    rest_issue,
    schema_payload,
    text_value,
)
from tests.test_board_fields import FakePacer
from tests.test_reponame import RecordingLock
from tests.test_tracker import FakeTracker, item_payload, reading

APP = "acme/app"
DEMO = "example/demo"
T0 = 1_800_000_100.0

TWO_REPO_TOML = """\
[[repo]]
name = "app"
tracker.repo = "acme/app"
tracker.operators = ["alice"]

[[repo]]
name = "demo"
tracker.repo = "example/demo"
tracker.variant = "board"
tracker.operators = ["alice"]

[repo.board]
project_owner = "example"
project_number = 3
"""


class FakeBoardTracker(FakeTracker):
    """A ``FakeTracker`` with a scripted board side: schema plus poll.

    ``board_items`` are returned by ``poll``; ``poll_error`` fails the
    poll, ``schema_error`` fails ``board_schema``. Every call is recorded
    in ``board_calls``.
    """

    def __init__(self, items=(), board_items=(), poll_error=None, schema_error=None):
        super().__init__(items)
        self.board_items = list(board_items)
        self.poll_error = poll_error
        self.schema_error = schema_error
        self.board_calls = []

    def board_schema(self):
        self.board_calls.append("schema")
        if self.schema_error is not None:
            raise self.schema_error
        return BoardSchema(project_id="PVT_1", fields={})

    @property
    def board_poll_pages(self):
        return 5

    def poll(self, schema, *, after=None, max_pages, stored=None):
        self.board_calls.append(("poll", after, max_pages))
        if self.poll_error is not None:
            raise self.poll_error
        return list(self.board_items), None


class Proc:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeGit:
    def __init__(self):
        self.calls = []

    def __call__(self, args, cwd):
        self.calls.append((list(args), cwd))
        return Proc(0, "")


class WiringCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-board-wiring-")
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TWO_REPO_TOML)
        self.store = board.open_store(os.path.join(self.root, "board.sqlite"))
        self.addCleanup(self.store.close)
        self.out = io.StringIO()
        self.err = io.StringIO()
        self.git = FakeGit()

    def factory_for(self, mapping):
        def factory(tracker_repo):
            return mapping[tracker_repo]

        return factory

    def run_sync(self, factory, names=(), **over):
        params = {
            "resync": False,
            "audit": None,
            "as_json": False,
            "tracker": FakeTracker(),
            "store": self.store,
            "git": self.git,
            "now": T0,
            "out": self.out,
            "err": self.err,
            "tracker_factory": factory,
            "lock": RecordingLock(),
            "lock_path": "/state/drive.lock",
        }
        params.update(over)
        return syncli.sync_root(self.root, list(names), **params)

    def run_mirror(self, factory, names=(), **over):
        params = {
            "limit": None,
            "as_json": False,
            "tracker": FakeTracker(),
            "store": self.store,
            "git": self.git,
            "now": T0,
            "out": self.out,
            "err": self.err,
            "tracker_factory": factory,
            "lock": RecordingLock(),
            "lock_path": "/state/drive.lock",
        }
        params.update(over)
        return mirrorcli.mirror_root(self.root, list(names), **params)


class SyncFanOutTest(WiringCase):
    def test_board_step_runs_for_board_repos_only(self):
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            board_items=[reading(repo=DEMO, number=7, updated_at=T0, extra={"area": "Backend"})],
        )
        code = self.run_sync(self.factory_for({APP: app, DEMO: demo}))
        self.assertEqual(code, 0)
        row, _ = self.store.item(APP, 1, now=T0)
        self.assertEqual(row.title, "Title")
        row, _ = self.store.item(DEMO, 7, now=T0)
        self.assertEqual(row.extra.get("area"), "Backend")
        self.assertEqual(
            self.store.get_cursor(DEMO, sync.BOARD_CURSOR_NAME), tracker.format_cursor(T0)
        )
        self.assertEqual(demo.board_calls[0], "schema")
        self.assertEqual(demo.board_calls[1], ("poll", None, 5))
        self.assertEqual(app.calls, [("changes", APP, None), ("item", APP, 1)])

    def test_board_detail_lands_in_json_but_label_repos_do_not_carry_it(self):
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            board_items=[reading(repo=DEMO, number=7, updated_at=T0)],
        )
        self.assertEqual(self.run_sync(self.factory_for({APP: app, DEMO: demo}), as_json=True), 0)
        doc = json.loads(self.out.getvalue())
        self.assertEqual(doc["repos"]["demo"]["board_seen"], 1)
        self.assertEqual(doc["repos"]["demo"]["board_cursor"], tracker.format_cursor(T0))
        self.assertNotIn("board_seen", doc["repos"]["app"])
        self.assertNotIn("board_cursor", doc["repos"]["app"])
        self.assertIn("board", self.out.getvalue())

    def test_board_variant_without_a_reader_is_exit_four_naming_the_repo(self):
        app = FakeTracker()
        code = self.run_sync(self.factory_for({APP: app, DEMO: FakeTracker()}))
        self.assertEqual(code, 4)
        self.assertIn("demo", self.err.getvalue())

    def test_board_poll_failure_degrades_to_store_data(self):
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            poll_error=tracker.TrackerError("board unreachable: gone"),
        )
        code = self.run_sync(self.factory_for({APP: app, DEMO: demo}))
        self.assertEqual(code, 0)
        row, _ = self.store.item(DEMO, 7, now=T0)
        self.assertEqual(row.title, "Title")
        self.assertIsNone(self.store.get_cursor(DEMO, sync.BOARD_CURSOR_NAME))
        self.assertIn("board unreachable", self.err.getvalue())

    def test_board_budget_exhaustion_keeps_store_data(self):
        app = FakeTracker()
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            schema_error=tracker.TrackerRateLimited("rate limit", 60.0),
        )
        code = self.run_sync(self.factory_for({APP: app, DEMO: demo}))
        self.assertEqual(code, 0)
        row, _ = self.store.item(DEMO, 7, now=T0)
        self.assertEqual(row.title, "Title")
        self.assertIn("rate limit", self.err.getvalue())

    def test_resync_runs_the_board_step(self):
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            board_items=[reading(repo=DEMO, number=7, updated_at=T0)],
        )
        code = self.run_sync(self.factory_for({APP: FakeTracker(), DEMO: demo}), resync=True)
        self.assertEqual(code, 0)
        self.assertEqual(
            self.store.get_cursor(DEMO, sync.BOARD_CURSOR_NAME), tracker.format_cursor(T0)
        )

    def test_audit_rereads_through_the_board_item(self):
        self.store.upsert_item(
            board.Item(repo=DEMO, number=7, tracker_updated_at=T0 - 200, author="alice"),
            operators=["alice"],
            now=T0 - 200,
        )
        demo = FakeBoardTracker(
            board_items=[reading(repo=DEMO, number=7, updated_at=T0)],
        )
        demo.by_key[(DEMO, 7)] = reading(repo=DEMO, number=7, updated_at=T0)
        code = self.run_sync(self.factory_for({APP: FakeTracker(), DEMO: demo}), audit=1)
        self.assertEqual(code, 0)
        self.assertIn(("item", DEMO, 7), demo.calls)


class MirrorSplitTest(WiringCase):
    def seed(self, repo, number, author="alice"):
        self.store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                tracker_updated_at=T0 - 100,
                author=author,
            ),
            operators=[author],
            now=T0 - 100,
        )
        self.store.enqueue(repo, number, "agent", "agent-1", now=T0 - 50)

    def test_each_repo_writes_through_its_own_tracker(self):
        self.seed(APP, 1)
        self.seed(DEMO, 7)
        app = FakeTracker()
        demo = FakeBoardTracker()
        code = self.run_mirror(self.factory_for({APP: app, DEMO: demo}))
        self.assertEqual(code, 0)
        self.assertIn(("write", APP, 1, "agent", "agent-1"), app.calls)
        self.assertIn(("write", DEMO, 7, "agent", "agent-1"), demo.calls)

    def test_limit_decrements_across_repos(self):
        self.seed(APP, 1)
        self.seed(DEMO, 7)
        app = FakeTracker()
        demo = FakeBoardTracker()
        code = self.run_mirror(self.factory_for({APP: app, DEMO: demo}), limit=1)
        self.assertEqual(code, 0)
        self.assertIn(("write", APP, 1, "agent", "agent-1"), app.calls)
        self.assertNotIn(("write", DEMO, 7, "agent", "agent-1"), demo.calls)
        queued = list(self.store.queued_writes())
        self.assertEqual([(row.repo, row.number) for row in queued], [(DEMO, 7)])

    def test_unknown_repo_is_exit_four_naming_the_repo(self):
        self.seed(DEMO, 7)
        code = self.run_mirror(self.factory_for({APP: FakeTracker()}))
        self.assertEqual(code, 4)
        self.assertIn("demo", self.err.getvalue())


class PushReposTest(unittest.TestCase):
    def test_merged_outcome_sums_and_stops_once(self):
        import os
        import tempfile

        from tests.test_mirror import MirrorTracker

        tmp = tempfile.TemporaryDirectory(prefix="korapy-push-repos-")
        self.addCleanup(tmp.cleanup)
        store = board.open_store(os.path.join(tmp.name, "board.sqlite"))
        self.addCleanup(store.close)
        for repo, number in ((APP, 1), (DEMO, 7)):
            store.upsert_item(
                board.Item(repo=repo, number=number, tracker_updated_at=1000.0, author="alice"),
                operators=["alice"],
                now=1000.0,
            )
            store.enqueue(repo, number, "agent", "agent-1", now=1500.0)
        first, second = MirrorTracker(), MirrorTracker()
        result = mirror.push_repos(
            store,
            [(APP, first), (DEMO, second)],
            operators={APP: ["alice"], DEMO: ["alice"]},
            now=1600.0,
        )
        self.assertEqual(result.sent, 2)
        self.assertEqual(result.errors, ())
        self.assertEqual(first.writes, [(APP, 1, "agent", "agent-1")])
        self.assertEqual(second.writes, [(DEMO, 7, "agent", "agent-1")])

    def test_limit_spans_repos(self):
        import os
        import tempfile

        from tests.test_mirror import MirrorTracker

        tmp = tempfile.TemporaryDirectory(prefix="korapy-push-repos-")
        self.addCleanup(tmp.cleanup)
        store = board.open_store(os.path.join(tmp.name, "board.sqlite"))
        self.addCleanup(store.close)
        for repo, number in ((APP, 1), (DEMO, 7)):
            store.upsert_item(
                board.Item(repo=repo, number=number, tracker_updated_at=1000.0, author="alice"),
                operators=["alice"],
                now=1000.0,
            )
            store.enqueue(repo, number, "agent", "agent-1", now=1500.0)
        first, second = MirrorTracker(), MirrorTracker()
        result = mirror.push_repos(
            store,
            [(APP, first), (DEMO, second)],
            operators={APP: ["alice"], DEMO: ["alice"]},
            now=1600.0,
            limit=1,
        )
        self.assertEqual(result.sent, 1)
        self.assertEqual(first.writes, [(APP, 1, "agent", "agent-1")])
        self.assertEqual(second.writes, [])


class DriveFanOutTest(WiringCase):
    def run_pass(self, factory, **fields):
        from tests.test_drive import hermetic_pass

        params = {
            "tracker_factory": factory,
            "operators": {APP: ["alice"], DEMO: ["alice"]},
        }
        params.update(fields)
        return hermetic_pass(
            self.store,
            os.path.join(self.tmp.name, "drive.lock"),
            self.out,
            self.err,
            plan=False,
            found=(),
            **params,
        )

    def seed_row(self, repo, number, author="alice"):
        self.store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                tracker_updated_at=T0 - 100,
                author=author,
            ),
            operators=["alice"],
            now=T0 - 100,
        )

    def test_pass_syncs_and_mirrors_each_repo_through_its_tracker(self):
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        demo = FakeBoardTracker(
            items=[reading(repo=DEMO, number=7, updated_at=T0)],
            board_items=[reading(repo=DEMO, number=7, updated_at=T0)],
        )
        self.seed_row(APP, 1)
        self.seed_row(DEMO, 7)
        self.store.enqueue(APP, 1, "agent", "agent-1", now=T0 - 50)
        self.store.enqueue(DEMO, 7, "agent", "agent-7", now=T0 - 50)
        code = self.run_pass(self.factory_for({APP: app, DEMO: demo}))
        self.assertEqual(code, 0)
        row, _ = self.store.item(DEMO, 7, now=T0)
        self.assertIsNotNone(row)
        self.assertEqual(
            self.store.get_cursor(DEMO, sync.BOARD_CURSOR_NAME),
            tracker.format_cursor(T0),
        )
        self.assertEqual(list(self.store.queued_writes()), [])
        self.assertIn(("write", APP, 1, "agent", "agent-1"), app.calls)
        self.assertIn(("write", DEMO, 7, "agent", "agent-7"), demo.calls)

    def test_repo_unknown_to_the_factory_is_an_error_line(self):
        self.seed_row("acme/ghost", 9)
        self.seed_row(APP, 1)
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        code = self.run_pass(self.factory_for({APP: app}))
        self.assertEqual(code, 0)
        self.assertIn("acme/ghost", self.err.getvalue())

    def test_freshness_reread_uses_the_factory_tracker(self):
        self.seed_row(DEMO, 7)
        demo = FakeBoardTracker()
        demo.by_key[(DEMO, 7)] = reading(repo=DEMO, number=7, updated_at=T0)
        live, problem = drive.refresh_row(
            self.store,
            self.factory_for({DEMO: demo}),
            DEMO,
            7,
            operators=["alice"],
            now=T0,
            stale_after=0,
        )
        self.assertIsNone(problem)
        self.assertEqual(live.number, 7)
        self.assertIn(("item", DEMO, 7), demo.calls)


class ProductionTrackersTest(WiringCase):
    def test_builds_one_tracker_per_variant(self):
        from korapy.github.tracker import GithubTracker
        from korapy.trackers import BoardBackedTracker as Backed

        mapping, problem = trackers.production_trackers(self.root, ["app", "demo"], git=self.git)
        self.assertIsNone(problem)
        self.assertIsInstance(mapping["app"].tracker, GithubTracker)
        self.assertEqual(mapping["app"].variant, "labels")
        self.assertEqual(mapping["app"].tracker_repo, APP)
        self.assertIsInstance(mapping["demo"].tracker, Backed)
        self.assertEqual(mapping["demo"].variant, "board")
        self.assertEqual(mapping["demo"].tracker_repo, DEMO)

    def test_bad_variant_is_a_problem_naming_the_repo(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                TWO_REPO_TOML.replace('tracker.variant = "board"', 'tracker.variant = "bord"')
            )
        mapping, problem = trackers.production_trackers(self.root, ["app", "demo"], git=self.git)
        self.assertEqual(mapping, {})
        detail = problem or ""
        self.assertIn("demo", detail)
        self.assertIn("tracker.variant", detail)

    def test_entries_share_one_transport(self):
        from korapy.github import transport as ghtransport

        built = []
        real = ghtransport.HttpTransport

        def spy(**kwargs):
            inst = real(**kwargs)
            built.append((inst, kwargs))
            return inst

        with mock.patch.object(ghtransport, "HttpTransport", side_effect=spy):
            mapping, problem = trackers.production_trackers(
                self.root, ["app", "demo"], git=self.git
            )
        self.assertIsNone(problem)
        # One labels entry plus one board entry share one transport:
        # one token subprocess and one keep-alive set for both.
        self.assertEqual(len(built), 1)
        (inst, kwargs) = built[0]
        self.assertIs(getattr(mapping["demo"].tracker, "_run"), inst)
        self.assertIn("etags", kwargs)

    def test_threaded_carried_is_shared_and_builds_nothing(self):
        from korapy.github import transport as ghtransport

        carried = ghtransport.HttpTransport(token="token-for-sharing-test")
        with mock.patch.object(
            ghtransport,
            "HttpTransport",
            side_effect=AssertionError("the pass transport must be shared, not built"),
        ):
            mapping, problem = trackers.production_trackers(
                self.root, ["app", "demo"], git=self.git, carried=carried
            )
        self.assertIsNone(problem)
        self.assertIs(getattr(mapping["demo"].tracker, "_run"), carried)

    def test_rest_budget_wraps_the_labels_runner(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(1)

        def fake_transport(args, *rest, **kwargs):
            return "{}"

        def passthrough(args, *, run, **kwargs):
            return run(args)

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=fake_transport):
                with mock.patch.object(
                    trackers, "paced_run_with_reset_wait", side_effect=passthrough
                ):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["app"], git=self.git, rest_budget=budget
                    )
                    self.assertIsNone(problem)
                    run = getattr(mapping["app"].tracker, "_run")
                    run(["api", "repos/acme/app"])
                    self.assertEqual(budget.spent, 1)
                    with self.assertRaises(trackers.RestBudgetSpent):
                        run(["api", "repos/acme/app"])
                    self.assertEqual(budget.spent, 1)

    def test_rest_budget_wraps_the_board_runner(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(1)

        def fake_transport(args, *rest, **kwargs):
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=fake_transport):
                mapping, problem = trackers.production_trackers(
                    self.root, ["demo"], git=self.git, rest_budget=budget
                )
        self.assertIsNone(problem)
        run = getattr(mapping["demo"].tracker, "_run")
        run(["api", "repos/example/demo"])
        self.assertEqual(budget.spent, 1)
        with self.assertRaises(trackers.RestBudgetSpent):
            run(["api", "repos/example/demo"])
        self.assertEqual(budget.spent, 1)

    def test_labels_runner_tags_the_threaded_caller(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(
                ghtransport, "HttpTransport", return_value=lambda args, **kwargs: "{}"
            ):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["app"], git=self.git, caller="profile"
                    )
                    self.assertIsNone(problem)
                    item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "profile")

    def test_labels_runner_defaults_to_the_drive_caller(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(
                ghtransport, "HttpTransport", return_value=lambda args, **kwargs: "{}"
            ):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["app"], git=self.git
                    )
                    self.assertIsNone(problem)
                    item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "drive")

    def test_labels_runner_without_http_tags_the_threaded_caller(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                mapping, problem = trackers.production_trackers(
                    self.root, ["app"], git=self.git, caller="profile"
                )
                self.assertIsNone(problem)
                item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "profile")

    def test_labels_runner_without_http_defaults_to_the_drive_caller(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                mapping, problem = trackers.production_trackers(self.root, ["app"], git=self.git)
                self.assertIsNone(problem)
                item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "drive")

    def test_labels_runner_draws_the_agent_share_when_asked(self):
        from korapy.github import gh
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(
                ghtransport, "HttpTransport", return_value=lambda args, **kwargs: "{}"
            ):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["app"], git=self.git, priority=gh.AGENT_PRIORITY
                    )
                    self.assertIsNone(problem)
                    item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_labels_runner_defaults_to_the_loop_share(self):
        from korapy.github import gh
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(
                ghtransport, "HttpTransport", return_value=lambda args, **kwargs: "{}"
            ):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["app"], git=self.git
                    )
                    self.assertIsNone(problem)
                    item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("priority"), gh.LOOP_PRIORITY)

    def test_labels_runner_without_http_draws_the_agent_share_when_asked(self):
        from korapy.github import gh
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                mapping, problem = trackers.production_trackers(
                    self.root, ["app"], git=self.git, priority=gh.AGENT_PRIORITY
                )
                self.assertIsNone(problem)
                item = mapping["app"].tracker.item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_board_runner_ignores_the_agent_share(self):
        """A board entry keeps the loop share even when asked for agent.

        The board reader paces its own GraphQL and per-item REST at
        its own sites, so the threaded priority never reaches it: the
        entry's runner stays the raw pass transport instead of an
        agent-share paced runner.
        """
        from korapy.github import gh
        from korapy.github import transport as ghtransport

        carried = lambda args, **kwargs: "{}"  # noqa: E731 - one-line test fake
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=carried):
                mapping, problem = trackers.production_trackers(
                    self.root, ["demo"], git=self.git, priority=gh.AGENT_PRIORITY
                )
        self.assertIsNone(problem)
        self.assertIs(getattr(mapping["demo"].tracker, "_run"), carried)

    def test_board_runner_keeps_the_board_caller(self):
        """A board entry still logs ``board`` under a verb caller.

        ``show --ticket`` builds its tracker with ``caller="profile"``
        (launches with ``"launch"``); the board branch ignores the
        threaded tag the way it ignores the priority, so the schema
        two-alias read, the single-item GraphQL read and the per-item
        REST read all log ``board``, apart from the same verb's labels
        reads.
        """
        from korapy.github import board as boardmod
        from korapy.github import gh
        from korapy.github import transport as ghtransport
        from tests.test_trackers import single_node, single_payload

        for verb_caller in ("launch", "profile"):
            seen = []

            def fake_graphql(query, **kwargs):
                seen.append(kwargs.get("caller"))
                return single_payload([single_node("PVT_1", 7)])

            def fake_two_alias(query, variables, run, pacer, **kwargs):
                seen.append(kwargs.get("caller"))
                return schema_payload(*full_schema_fields())

            def fake_paced(args, **kwargs):
                seen.append(kwargs.get("caller"))
                return json.dumps(item_payload(7))

            with mock.patch.object(ghtransport, "http_selected", return_value=False):
                with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
                    with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
                        with mock.patch.object(
                            gh, "paced_run_with_reset_wait", side_effect=fake_paced
                        ):
                            mapping, problem = trackers.production_trackers(
                                self.root, ["demo"], git=self.git, caller=verb_caller
                            )
                            self.assertIsNone(problem)
                            item = mapping["demo"].tracker.item("example/demo", 7)
            self.assertEqual(item.number, 7)
            self.assertGreaterEqual(len(seen), 3)
            self.assertEqual(seen, ["board"] * len(seen))

    def test_rest_budget_stops_board_per_item_reads(self):
        """A spent pass budget stops the board poll's per-item REST reads.

        The poll's own GraphQL counts against the same budget (its
        schema and items reads spend the shared bucket past the
        slice otherwise); the poll then fails with a ``TrackerError``
        naming the cap (the way any other outage reads) instead of
        reading past it, so the sync step reports it and carries the
        rest to the next pass. Fakes only: the ``gh`` runner is a
        scripted double, so no subprocess runs.
        """
        from typing import cast

        from korapy import tracker as iface
        from korapy.github import gh
        from korapy.github import transport as ghtransport
        from tests.test_board_reader import item_node, items_payload

        budget = trackers.RestBudget(3)
        run = BoardFakeRun()
        run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
        changed = "2026-10-28T13:00:00Z"
        run.script(
            "BoardItems",
            [
                items_payload(
                    [
                        item_node(1, repo=DEMO, updated=changed, issue_updated=changed),
                        item_node(2, repo=DEMO, updated=changed, issue_updated=changed),
                    ],
                    end=None,
                    more=False,
                )
            ],
        )
        rest_issue(run, 1, repo=DEMO, title="First", updated_at=changed)
        rest_issue(run, 2, repo=DEMO, title="Second", updated_at=changed)
        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(gh, "run", run):
                with mock.patch.object(gh, "_pacer", return_value=FakePacer()):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["demo"], git=self.git, rest_budget=budget
                    )
                    self.assertIsNone(problem)
                    tracker = cast(trackers.BoardBackedTracker, mapping["demo"].tracker)
                    with self.assertRaises(iface.TrackerError) as caught:
                        tracker.poll(tracker.board_schema(), max_pages=10, stored={})
        self.assertIn("rest budget spent (cap 3", str(caught.exception))
        self.assertEqual(budget.spent, 3)
        rest = [args for args, _ in run.calls if args[1] != "graphql"]
        self.assertEqual(rest, [["api", f"repos/{DEMO}/issues/1"]])

    def test_rest_budget_stops_board_poll_on_the_transport(self):
        """A spent pass budget stops the board poll on the http transport too.

        The board entry's runner on the http transport is the shared
        transport wrapped by the pass budget (its poll's GraphQL
        counting like REST, the way the ``gh`` fallback's does), so the
        poll fails with a ``TrackerError`` naming the cap instead of
        reading past it, and the second per-item REST read never runs.
        Fakes only: the transport is a scripted double, so no network
        runs.
        """
        from typing import cast

        from korapy import tracker as iface
        from korapy.github import gh
        from korapy.github import transport as ghtransport
        from tests.test_board_reader import item_node, items_payload

        budget = trackers.RestBudget(3)
        run = BoardFakeRun()
        run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
        changed = "2026-10-28T13:00:00Z"
        run.script(
            "BoardItems",
            [
                items_payload(
                    [
                        item_node(1, repo=DEMO, updated=changed, issue_updated=changed),
                        item_node(2, repo=DEMO, updated=changed, issue_updated=changed),
                    ],
                    end=None,
                    more=False,
                )
            ],
        )
        rest_issue(run, 1, repo=DEMO, title="First", updated_at=changed)
        rest_issue(run, 2, repo=DEMO, title="Second", updated_at=changed)
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=run):
                with mock.patch.object(gh, "_pacer", return_value=FakePacer()):
                    mapping, problem = trackers.production_trackers(
                        self.root, ["demo"], git=self.git, rest_budget=budget
                    )
                    self.assertIsNone(problem)
                    tracker = cast(trackers.BoardBackedTracker, mapping["demo"].tracker)
                    with self.assertRaises(iface.TrackerError) as caught:
                        tracker.poll(tracker.board_schema(), max_pages=10, stored={})
        self.assertIn("rest budget spent (cap 3", str(caught.exception))
        self.assertEqual(budget.spent, 3)
        rest = [args for args, _ in run.calls if args[1] != "graphql"]
        self.assertEqual(rest, [["api", f"repos/{DEMO}/issues/1"]])


class DoctorFetchTest(unittest.TestCase):
    def test_production_fetch_uses_the_factory(self):
        from korapy import doctor
        from korapy.github import gh

        cfg = config()
        with mock.patch.object(trackers, "board_snapshot_for", return_value="SNAPSHOT") as fetch:
            found = doctor.production_board_fetch(cfg)
        self.assertEqual(found, "SNAPSHOT")
        args, kwargs = fetch.call_args
        self.assertIs(args[0], cfg)
        self.assertIs(kwargs["run"], gh.run)

    def test_production_membership_uses_the_factory(self):
        from korapy import doctor
        from korapy.github import gh

        cfg = config()
        with mock.patch.object(
            trackers, "board_issue_refs_for", return_value={("example/demo", 7)}
        ) as fetch:
            found = doctor.production_board_issue_refs(cfg)
        self.assertEqual(found, {("example/demo", 7)})
        args, kwargs = fetch.call_args
        self.assertIs(args[0], cfg)
        self.assertIs(kwargs["run"], gh.run)


class RealTrackerEndToEndTest(WiringCase):
    """One board repo end to end through the real tracker, canned payloads only."""

    def canned_demo(self):
        run = BoardFakeRun()
        run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
        page = {
            "node": {
                "items": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {
                            "id": "PVTI-7",
                            "updatedAt": "2026-10-28T13:00:00Z",
                            "content": {
                                "__typename": "Issue",
                                "number": 7,
                                "updatedAt": "2026-10-28T12:00:00Z",
                                "repository": {"nameWithOwner": DEMO},
                            },
                            "fieldValues": {"nodes": [text_value("F_agent", "Agent", "agent-1")]},
                        }
                    ],
                }
            }
        }
        run.script("BoardItems", [page, page])
        run.script(
            "BoardWriteText",
            [{"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI-7"}}}],
        )
        run.add_rest(
            f"repos/{DEMO}/issues?state=all&sort=updated&direction=asc&per_page=100",
            [item_payload(7)],
        )
        rest_issue(run, 7, repo=DEMO)
        return run

    def test_sync_push_and_mirror_through_the_real_board_tracker(self):
        run = self.canned_demo()
        real = trackers.BoardBackedTracker(config(), run, pacer=FakePacer(), max_pages=5)
        app = FakeTracker([reading(repo=APP, number=1, updated_at=T0)])
        for repo, number in ((APP, 1), (DEMO, 7)):
            self.store.upsert_item(
                board.Item(repo=repo, number=number, tracker_updated_at=1000.0, author="alice"),
                operators=["alice"],
                now=1000.0,
            )
        self.store.enqueue(APP, 1, "agent", "agent-1", now=T0)
        self.store.enqueue(DEMO, 7, "agent", "agent-9", now=T0)
        code = self.run_sync(self.factory_for({APP: app, DEMO: real}), as_json=True, push=True)
        self.assertEqual(code, 0)
        row, _ = self.store.item(DEMO, 7, now=T0)
        self.assertEqual(row.tracker_updated_at, tracker.parse_cursor("2026-10-28T13:00:00Z"))
        doc = json.loads(self.out.getvalue())
        self.assertEqual(doc["repos"]["demo"]["board_seen"], 1)
        self.assertEqual(doc["mirror"]["sent"], 2)
        writes = run.graphql_variables("BoardWriteText")
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]["text"], "agent-9")
        self.assertEqual(len(run.graphql_variables("BoardSchemaByNumber")), 1)


class RestCallerTagTest(unittest.TestCase):
    """Board-mode REST reads tag `board`.

    The paged issue listing and the repo-id read pace through
    `paced_run_with_reset_wait` at their own sites, so they thread
    the board caller tag instead of the drive default; `gh-calls`
    then attributes board traffic apart from loop reads.
    """

    def test_issue_listing_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "[]"

        with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=paced):
            entries = list(
                boardmod._list_issue_entries(
                    lambda args, **kwargs: self.fail("the paced runner owns the call"),
                    FakePacer(),
                    "acme/app",
                    "open",
                )
            )
        self.assertEqual(entries, [])
        self.assertEqual(seen.get("caller"), "board")

    def test_repo_id_read_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps({"node_id": "R_1"})

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the paced runner owns the call")
        )
        with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=paced):
            self.assertEqual(provisioner._fetch_repo_id("acme/app"), "R_1")
        self.assertEqual(seen.get("caller"), "board")

    def test_per_item_read_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the paced runner owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=paced):
            item, _milestone = reader._issues.read_issue("acme/app", 7)
        self.assertEqual(item.number, 7)
        self.assertEqual(seen.get("caller"), "board")


class GraphqlCallerTagTest(unittest.TestCase):
    """Board-mode GraphQL reads and writes tag `board`.

    Every board GraphQL path paces through the shared bucket at its
    own site: the reader's schema, item and write reads, the
    provisioner's owner, project and mutation reads, and the shared
    issue adder. Each threads the board caller tag instead of the
    drive default, so `gh-calls` attributes board traffic apart from
    loop reads.
    """

    def test_page_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"node": {"items": {"nodes": []}}}

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            nodes, after = reader._page("PVT_1", None)
        self.assertEqual((nodes, after), ([], None))
        self.assertEqual(seen.get("caller"), "board")

    def test_fetch_project_by_id_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"node": {"id": "PVT_9"}}

        reader = boardmod.BoardReader(
            config(project_id="PVT_9", project_number=None),
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertEqual(reader._fetch_project(), {"id": "PVT_9"})
        self.assertEqual(seen.get("caller"), "board")

    def test_fetch_project_by_number_tags_board(self):
        from korapy.github import board as boardmod

        seen = {}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            seen.update(kwargs)
            return schema_payload(*full_schema_fields())

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the two-alias helper owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
            project = reader._fetch_project()
        self.assertEqual(project["id"], "PVT_1")
        self.assertEqual(seen.get("caller"), "board")

    def test_owner_boards_tags_board(self):
        from korapy.github import board as boardmod

        seen = {}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            seen.update(kwargs)
            return {
                "user": {"projectsV2": {"nodes": [], "pageInfo": {"hasNextPage": False}}},
                "organization": None,
            }

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the two-alias helper owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
            self.assertEqual(reader._owner_boards("example"), ())
        self.assertEqual(seen.get("caller"), "board")

    def test_write_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        node = {
            "id": "PVTI-7",
            "updatedAt": "2026-10-28T13:00:00Z",
            "content": {
                "__typename": "Issue",
                "number": 7,
                "updatedAt": "2026-10-28T12:00:00Z",
                "repository": {"nameWithOwner": "example/demo"},
            },
            "fieldValues": {"nodes": [text_value("F_agent", "Agent", "agent-1")]},
        }
        seen = []

        def fake_graphql(query, **kwargs):
            seen.append(kwargs.get("caller"))
            if "BoardItems" in query:
                return {"node": {"items": {"nodes": [node]}}}
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI-7"}}}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            return schema_payload(*full_schema_fields())

        writer = boardmod.BoardTracker(
            config(),
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
            pacer=FakePacer(),
            max_pages=5,
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
                writer.write("example/demo", 7, "agent", "agent-9")
        self.assertEqual(seen, ["board", "board"])

    def test_resolve_owner_tags_board(self):
        from korapy.github import board as boardmod
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            seen.update(kwargs)
            return {"user": {"id": "U_1"}, "organization": None}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the two-alias helper owns the call")
        )
        with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
            self.assertEqual(provisioner._resolve_owner("example"), ("user", "U_1"))
        self.assertEqual(seen.get("caller"), "board")

    def test_read_project_by_id_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}
        project = {
            "id": "PVT_1",
            "number": 3,
            "title": "Board",
            "public": True,
            "repositories": {"nodes": []},
            "fields": {"nodes": []},
        }

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"node": project}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            parsed = provisioner._read_project_by_id("PVT_1")
        self.assertEqual(parsed[0], "PVT_1")
        self.assertEqual(seen.get("caller"), "board")

    def test_make_private_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"updateProjectV2": {"projectV2": {}}}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertIsNone(provisioner._make_private("PVT_1"))
        self.assertEqual(seen.get("caller"), "board")

    def test_create_board_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        project = {
            "id": "PVT_1",
            "number": 3,
            "title": "Board",
            "public": True,
            "repositories": {"nodes": []},
            "fields": {"nodes": []},
        }
        payloads = [
            {"createProjectV2": {"projectV2": {"id": "PVT_1"}}},
            {"node": project},
        ]
        seen = []

        def fake_graphql(query, **kwargs):
            seen.append(kwargs.get("caller"))
            return payloads.pop(0)

        provisioner, spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            parsed = provisioner._create_board(spec, "U_1", None)
        self.assertEqual(parsed[0], "PVT_1")
        self.assertEqual(seen, ["board", "board"])

    def test_provisioner_add_item_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"addProjectV2ItemById": {"item": {"id": "I_1"}}}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertEqual(provisioner._add_item("PVT_1", "IC_1"), "I_1")
        self.assertEqual(seen.get("caller"), "board")

    def test_populate_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = []

        def fake_graphql(query, **kwargs):
            seen.append(kwargs.get("caller"))
            return {"node": {"items": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the paced runners own the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            with mock.patch.object(gh, "paced_run_with_reset_wait", return_value="[]"):
                populated = provisioner.populate("PVT_1", "acme/app")
        self.assertEqual(populated.added, ())
        self.assertEqual(seen, ["board"])

    def test_fetch_single_tags_board(self):
        from korapy.github import gh

        from tests.test_trackers import backed_tracker, single_node, single_payload

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return single_payload([single_node("PVT_1", 7)])

        tracker = backed_tracker(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            node = tracker._fetch_single("PVT_1", "example/demo", 7)
        self.assertEqual(node["id"], "PVTI-7")
        self.assertEqual(seen.get("caller"), "board")

    def test_fetch_single_second_page_tags_board(self):
        from korapy.github import gh

        from tests.test_trackers import backed_tracker, single_node, single_payload

        seen = []
        pages = [
            single_payload(
                [single_node("PVT_OTHER", 7 + i) for i in range(100)], end="C1", more=True
            ),
            single_payload([single_node("PVT_1", 7)]),
        ]

        def fake_graphql(query, **kwargs):
            seen.append(kwargs.get("caller"))
            return pages.pop(0)

        tracker = backed_tracker(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            node = tracker._fetch_single("PVT_1", "example/demo", 7)
        self.assertEqual(node["id"], "PVTI-7")
        self.assertEqual(seen, ["board", "board"])

    def test_graphql_default_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {}

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertEqual(reader._graphql("query"), {})
        self.assertEqual(seen.get("caller"), "board")

    def test_graphql_body_default_tags_board(self):
        from korapy.github import board as boardmod

        seen = {}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            seen.update(kwargs)
            return {}

        reader = boardmod.BoardReader(
            config(),
            lambda args, **kwargs: self.fail("the two-alias runner owns the call"),
            pacer=FakePacer(),
        )
        with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
            self.assertEqual(reader._graphql_body("query"), {})
        self.assertEqual(seen.get("caller"), "board")


class BoardCallerDefaultTest(unittest.TestCase):
    """Board-only helpers default to the board caller tag.

    A board read added without ``caller=`` still logs ``board``,
    so one missed site cannot re-split a pass's board traffic
    across two tags; these pin each default the call sites rely on.
    """

    def test_paced_rest_default_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "[]"

        rest = boardmod._paced_rest(
            lambda args, **kwargs: self.fail("the paced runner owns the call"),
            FakePacer(),
        )
        with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=paced):
            rest(["api", "repos/acme/app/issues"])
        self.assertEqual(seen.get("caller"), "board")

    def test_two_alias_default_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def fake_log(args, **kwargs):
            seen.update(kwargs)

        def fake_run(args, **kwargs):
            return json.dumps({"data": {"user": {"id": "U_1"}, "organization": None}})

        with mock.patch.object(gh, "_log_call", side_effect=fake_log):
            data = boardmod._two_alias_data("query", {"login": "example"}, fake_run, FakePacer())
        self.assertEqual(data, {"user": {"id": "U_1"}, "organization": None})
        self.assertEqual(seen.get("caller"), "board")

    def test_mutate_default_tags_board(self):
        from korapy.github import board as boardmod
        from korapy.github import gh

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"updateProjectV2": {"projectV2": {}}}

        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            payload = boardmod._mutate(
                lambda args, **kwargs: self.fail("the GraphQL runner owns the call"),
                FakePacer(),
                "mutation",
                project="PVT_1",
            )
        self.assertEqual(payload, {"updateProjectV2": {"projectV2": {}}})
        self.assertEqual(seen.get("caller"), "board")

    def test_add_item_default_tags_board(self):
        from korapy.github import board as boardmod

        seen = {}

        def fake_mutate(run, pacer, query, **kwargs):
            seen.update(kwargs)
            return {"addProjectV2ItemById": {"item": {"id": "I_1"}}}

        with mock.patch.object(boardmod, "_mutate", side_effect=fake_mutate):
            self.assertEqual(
                boardmod._add_item(
                    lambda args, **kwargs: self.fail("the mutation owns the call"),
                    FakePacer(),
                    "PVT_1",
                    "IC_1",
                ),
                "I_1",
            )
        self.assertEqual(seen.get("caller"), "board")

    def test_add_missing_issues_default_tags_board(self):
        from korapy.github import board as boardmod

        seen = []

        def fake_add(run, pacer, project_id, content_id, **kwargs):
            seen.append(kwargs.get("caller"))
            return "I_9"

        with mock.patch.object(boardmod, "_add_item", side_effect=fake_add):
            adopted = boardmod.add_missing_issues(
                lambda args, **kwargs: self.fail("the issue add owns the call"),
                FakePacer(),
                project_id="PVT_1",
                present=set(),
                candidates=[("k", "IC_1", "example/demo#7")],
            )
        self.assertEqual(adopted.added, ("example/demo#7",))
        self.assertEqual(seen, ["board"])

    def test_provisioner_mutate_default_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"updateProjectV2": {"projectV2": {}}}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertEqual(
                provisioner._mutate("mutation", project="PVT_1"),
                {"updateProjectV2": {"projectV2": {}}},
            )
        self.assertEqual(seen.get("caller"), "board")

    def test_provisioner_read_default_tags_board(self):
        from korapy.github import gh
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"node": {"id": "PVT_1"}}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the GraphQL runner owns the call")
        )
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            self.assertEqual(
                provisioner._read("query", None, id="PVT_1"), {"node": {"id": "PVT_1"}}
            )
        self.assertEqual(seen.get("caller"), "board")

    def test_provisioner_read_owner_default_tags_board(self):
        from korapy.github import board as boardmod
        from tests.test_board_provision import provisioner_for

        seen = {}

        def fake_two_alias(query, variables, run, pacer, **kwargs):
            seen.update(kwargs)
            return {"user": {"id": "U_1"}, "organization": None}

        provisioner, _spec = provisioner_for(
            lambda args, **kwargs: self.fail("the two-alias helper owns the call")
        )
        with mock.patch.object(boardmod, "_two_alias_data", side_effect=fake_two_alias):
            self.assertEqual(
                provisioner._read_owner("query", login="example"),
                {"user": {"id": "U_1"}, "organization": None},
            )
        self.assertEqual(seen.get("caller"), "board")


class SetupCallerTagTest(unittest.TestCase):
    """The setup verbs' label-half reads log their own verb tag.

    ``github setup`` reads labels as ``github`` and ``board sweep``
    as ``board``, so neither collides with the loop reads' ``drive``
    in ``gh-calls``; the threaded tag only touches the labels path, a
    board entry with a table still builds its board tracker.
    """

    def labels_entry(self):
        return trackers.SetupEntry(
            name="app",
            tracker_repo="acme/app",
            operators=["alice"],
            variant="labels",
            board=None,
            max_pages=5,
            adopt_limit=1,
        )

    def read_caller(self, entry, **kwargs):
        seen = {}

        def paced(args, **call_kwargs):
            seen.update(call_kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            item = trackers.setup_tracker(entry, **kwargs).item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        return seen.get("caller")

    def read_priority(self, entry, **kwargs):
        seen = {}

        def paced(args, **call_kwargs):
            seen.update(call_kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            item = trackers.setup_tracker(entry, **kwargs).item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        return seen.get("priority")

    def test_labels_half_defaults_to_the_drive_caller(self):
        self.assertEqual(self.read_caller(self.labels_entry()), "drive")

    def test_labels_half_tags_the_threaded_caller(self):
        self.assertEqual(self.read_caller(self.labels_entry(), caller="github"), "github")

    def test_labels_half_defaults_to_the_agent_share(self):
        from korapy.github import gh

        self.assertEqual(self.read_priority(self.labels_entry()), gh.AGENT_PRIORITY)

    def test_labels_half_honors_an_explicit_loop_share(self):
        from korapy.github import gh

        self.assertEqual(
            self.read_priority(self.labels_entry(), priority=gh.LOOP_PRIORITY),
            gh.LOOP_PRIORITY,
        )

    def test_board_entry_with_a_table_ignores_the_caller(self):
        entry = trackers.SetupEntry(
            name="demo",
            tracker_repo="example/demo",
            operators=["alice"],
            variant="board",
            board=object(),
            max_pages=5,
            adopt_limit=1,
        )
        self.assertTrue(trackers.is_board_tracker(trackers.setup_tracker(entry, caller="github")))

    def test_board_entry_with_a_table_ignores_the_priority(self):
        from korapy.github import gh

        entry = trackers.SetupEntry(
            name="demo",
            tracker_repo="example/demo",
            operators=["alice"],
            variant="board",
            board=object(),
            max_pages=5,
            adopt_limit=1,
        )
        self.assertTrue(
            trackers.is_board_tracker(
                trackers.setup_tracker(entry, caller="github", priority=gh.AGENT_PRIORITY)
            )
        )

    def test_github_setup_wires_the_github_caller(self):
        import argparse

        from korapy import githubcli
        from korapy.github import gh

        seen = {}

        def fake_setup_root(root, names, **kwargs):
            seen.update(kwargs)
            return 0

        args = argparse.Namespace(
            repo=[],
            board=False,
            populate=False,
            plan=False,
            area=None,
            pool=None,
            board_owner=None,
            board_title=None,
        )
        with (
            mock.patch.object(githubcli.settings, "find_root", return_value="/tmp/root"),
            mock.patch.object(githubcli, "_production_cache", return_value=None),
            mock.patch.object(githubcli, "setup_root", side_effect=fake_setup_root),
        ):
            self.assertEqual(githubcli.cmd_setup(args), 0)
        self.assertIn("tracker_factory", seen)
        factory = seen["tracker_factory"]
        self.assertEqual(factory.keywords.get("caller"), "github")
        self.assertEqual(self.read_caller(self.labels_entry(), **factory.keywords), "github")
        self.assertEqual(
            self.read_priority(self.labels_entry(), **factory.keywords), gh.AGENT_PRIORITY
        )

    def test_board_sweep_wires_the_board_caller(self):
        import argparse

        from korapy import boardcli
        from korapy import drivestate
        from korapy.github import gh

        seen = {}

        def fake_sweep_root(root, names, **kwargs):
            seen.update(kwargs)
            return 0

        args = argparse.Namespace(repo=[], apply=False)
        with (
            mock.patch.object(boardcli.settings, "find_root", return_value="/tmp/root"),
            mock.patch.object(drivestate, "lock_path", return_value="/tmp/drive.lock"),
            mock.patch.object(boardcli, "sweep_root", side_effect=fake_sweep_root),
        ):
            self.assertEqual(boardcli.cmd_sweep(args), 0)
        self.assertIn("tracker_factory", seen)
        factory = seen["tracker_factory"]
        self.assertEqual(factory.keywords.get("caller"), "board")
        self.assertEqual(self.read_caller(self.labels_entry(), **factory.keywords), "board")
        self.assertEqual(
            self.read_priority(self.labels_entry(), **factory.keywords), gh.AGENT_PRIORITY
        )
