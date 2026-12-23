"""The one tracker factory: labels or board-backed, from resolved settings.

Pure construction over the injected ``gh`` seam: tests pass fakes, so no
network, no subprocess, no real state dir. Production passes the real
runners through ``build_tracker`` defaults.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import board, settings, sync
from korapy import tracker as iface
from korapy import trackers
from korapy.github import gh
from tests.test_board_fields import FakePacer
from tests.test_board_reader import (
    BoardFakeRun,
    config,
    date_value,
    full_schema_fields,
    label_value,
    number_value,
    rest_issue,
    schema_payload,
    select_value,
    text_value,
    user_value,
)
from tests.test_tracker import item_payload


class VariantsTest(unittest.TestCase):
    def test_labels_is_the_default(self):
        self.assertEqual(settings.REGISTRY["tracker.variant"].default, "labels")
        self.assertIn(settings.REGISTRY["tracker.variant"].default, trackers.VARIANTS)

    def test_exactly_labels_and_board(self):
        self.assertEqual(set(trackers.VARIANTS), {"labels", "board"})

    def test_settings_imports_the_canonical_set(self):
        self.assertIs(settings.VARIANTS, trackers.VARIANTS)

    def test_sync_help_names_every_variant(self):
        """The prose in ``sync.py`` lists the same set: a reader of the
        help sees every value ``settings`` accepts."""
        help_text = settings.REGISTRY["tracker.variant"].help
        for variant in trackers.VARIANTS:
            self.assertIn(variant, help_text)


class BuildTrackerTest(unittest.TestCase):
    def test_labels_builds_the_rest_tracker(self):
        from korapy.github.tracker import GithubTracker

        tracker = trackers.build_tracker(
            variant="labels", board=None, max_pages=5, run=lambda args: "{}"
        )
        self.assertIsInstance(tracker, GithubTracker)

    def test_board_builds_the_backed_tracker(self):
        from tests.test_board_reader import config

        tracker = trackers.build_tracker(
            variant="board", board=config(), max_pages=5, run=lambda args: "{}"
        )
        self.assertIsInstance(tracker, trackers.BoardBackedTracker)

    def test_unknown_variant_is_refused(self):
        with self.assertRaises(ValueError):
            trackers.build_tracker(
                variant="carrier-pigeon", board=None, max_pages=5, run=lambda args: "{}"
            )

    def test_board_without_a_table_is_refused(self):
        with self.assertRaisesRegex(ValueError, "board"):
            trackers.build_tracker(variant="board", board=None, max_pages=5, run=lambda args: "{}")

    def test_status_limit_reaches_the_backed_tracker(self):
        from typing import cast

        from tests.test_board_reader import config

        built = trackers.build_tracker(
            variant="board", board=config(), max_pages=5, run=lambda args: "{}"
        )
        self.assertIsInstance(built, trackers.BoardBackedTracker)
        self.assertIsNone(cast(trackers.BoardBackedTracker, built).board_status_limit)
        built = trackers.build_tracker(
            variant="board",
            board=config(),
            max_pages=5,
            run=lambda args: "{}",
            status_limit=7,
        )
        self.assertIsInstance(built, trackers.BoardBackedTracker)
        self.assertEqual(cast(trackers.BoardBackedTracker, built).board_status_limit, 7)

    def test_status_ids_come_from_the_board_config(self):
        from typing import cast

        from tests.test_board_reader import config

        built = trackers.build_tracker(
            variant="board",
            board=config(
                status_available="opt-a",
                status_claimed="opt-c",
                status_review="opt-r",
                status_done="opt-d",
            ),
            max_pages=5,
            run=lambda args: "{}",
        )
        from korapy import boardstatus

        self.assertIsInstance(built, trackers.BoardBackedTracker)
        self.assertEqual(
            cast(trackers.BoardBackedTracker, built).board_status_ids,
            {
                boardstatus.AVAILABLE: "opt-a",
                boardstatus.CLAIMED: "opt-c",
                boardstatus.REVIEW: "opt-r",
                boardstatus.DONE: "opt-d",
            },
        )


REPO = "example/demo"
T1 = "2026-10-28T13:00:00Z"
SINGLE_MARKER = "BoardItemByNumber"


def backed_tracker(run, **over):
    return trackers.BoardBackedTracker(config(**over), run, pacer=FakePacer(), max_pages=5)


def single_node(project_id, number, repo=REPO, updated=T1, values=()):
    return {
        "id": f"PVTI-{number}",
        "updatedAt": updated,
        "project": {"id": project_id},
        "fieldValues": {"nodes": list(values)},
    }


def single_payload(nodes, end=None, more=False):
    return {
        "repository": {
            "issue": {
                "projectItems": {
                    "pageInfo": {"hasNextPage": more, "endCursor": end},
                    "nodes": list(nodes),
                }
            }
        }
    }


def script_item(run, number, values=(), project_id="PVT_1", count=1):
    run.script(
        SINGLE_MARKER,
        [single_payload([single_node(project_id, number, values=list(values))])] * count,
    )
    return run


def script_schema(run, project_id="PVT_1"):
    run.script("BoardSchemaByNumber", [schema_payload(*full_schema_fields())])
    return run


def graphql_calls(run, marker):
    return run.graphql_variables(marker)


class BackedItemTest(unittest.TestCase):
    def test_item_merges_board_concepts_over_the_rest_issue(self):
        run = BoardFakeRun()
        script_schema(run)
        script_item(
            run,
            7,
            [
                text_value("F_agent", "Agent", "agent-1"),
                text_value("F_status", "Agent state", "working"),
                select_value("F_wf", "Status", "opt-s1", "In progress"),
                select_value("F_prio", "Priority", "opt-p0-id", "P0"),
            ],
        )
        rest_issue(run, 7, repo=REPO)
        found = backed_tracker(run).item(REPO, 7)
        self.assertEqual(found.repo, REPO)
        self.assertEqual(found.number, 7)
        self.assertEqual(found.agent, "agent-1")
        self.assertEqual(found.status, "working")
        self.assertEqual(found.extra["board_status"], "In progress")
        self.assertEqual(found.extra["priority"], "urgent")
        self.assertEqual(found.priority, "high")
        self.assertEqual(found.updated_at, iface.parse_cursor(T1))

    def test_item_skips_unmapped_field_values(self):
        run = BoardFakeRun()
        script_schema(run)
        script_item(
            run,
            7,
            [
                text_value("F_agent", "Agent", "agent-1"),
                select_value("F_prio", "Priority", "opt-p0-id", "P0"),
                date_value(),
                number_value(),
                label_value(),
                user_value(),
            ],
        )
        rest_issue(run, 7, repo=REPO)
        found = backed_tracker(run).item(REPO, 7)
        self.assertEqual(found.agent, "agent-1")
        self.assertEqual(found.extra["priority"], "urgent")

    def test_schema_is_fetched_once_per_instance(self):
        run = BoardFakeRun()
        script_schema(run)
        script_item(run, 7, count=2)
        rest_issue(run, 7, repo=REPO)
        tracker = backed_tracker(run)
        tracker.item(REPO, 7)
        tracker.item(REPO, 7)
        tracker.board_schema()
        self.assertEqual(len(graphql_calls(run, "BoardSchemaByNumber")), 1)
        self.assertEqual(len(graphql_calls(run, SINGLE_MARKER)), 2)

    def test_items_cost_one_live_schema_call_beside_a_warm_store_cache(self):
        """The item path never reads the store cache: the bound is one
        live schema call per instance, however many items it reads."""
        with tempfile.TemporaryDirectory(prefix="korapy-item-schema-") as tmp:
            with board.open_store(os.path.join(tmp, "board.sqlite")) as store:
                warm = BoardFakeRun()
                script_schema(warm)
                sync.cached_board_schema(store, backed_tracker(warm), REPO, now=0.0, max_age=60)
                run = BoardFakeRun()
                script_schema(run)
                nodes = [single_node("PVT_1", number) for number in (7, 8)]
                run.script(SINGLE_MARKER, [single_payload([node]) for node in nodes])
                rest_issue(run, 7, repo=REPO)
                rest_issue(run, 8, repo=REPO)
                tracker = backed_tracker(run)
                sync.cached_board_schema(store, tracker, REPO, now=1.0, max_age=60)
                self.assertEqual(graphql_calls(run, "BoardSchemaByNumber"), [])
                tracker.item(REPO, 7)
                tracker.item(REPO, 8)
                self.assertEqual(len(graphql_calls(run, "BoardSchemaByNumber")), 1)

    def test_reads_and_writes_share_the_one_fetch(self):
        from tests.test_board_writes import script_item as script_poll_item
        from tests.test_board_writes import script_mutation

        run = BoardFakeRun()
        script_schema(run)
        script_item(run, 7)
        script_poll_item(run, 7)
        script_mutation(run)
        rest_issue(run, 7, repo=REPO)
        tracker = backed_tracker(run)
        tracker.item(REPO, 7)
        tracker.write(REPO, 7, "agent", "agent-1")
        self.assertEqual(len(graphql_calls(run, "BoardSchemaByNumber")), 1)

    def test_item_needs_no_board_poll(self):
        run = BoardFakeRun()
        script_schema(run)
        script_item(run, 7)
        rest_issue(run, 7, repo=REPO)
        backed_tracker(run).item(REPO, 7)
        self.assertEqual(graphql_calls(run, "BoardItems"), [])

    def test_item_missing_from_the_board_is_fail_closed(self):
        run = BoardFakeRun()
        script_schema(run)
        run.script(SINGLE_MARKER, [single_payload([])])
        rest_issue(run, 7, repo=REPO)
        with self.assertRaises(iface.TrackerError):
            backed_tracker(run).item(REPO, 7)

    def test_item_with_no_live_issue_is_fail_closed(self):
        run = BoardFakeRun()
        script_schema(run)
        run.script(SINGLE_MARKER, [{"repository": {"issue": None}}])
        with self.assertRaises(iface.TrackerError):
            backed_tracker(run).item(REPO, 7)

    def test_malformed_single_page_is_fail_closed(self):
        run = BoardFakeRun()
        script_schema(run)
        run.script(SINGLE_MARKER, [{"repository": {"issue": {"projectItems": []}}}])
        rest_issue(run, 7, repo=REPO)
        with self.assertRaises(iface.TrackerError):
            backed_tracker(run).item(REPO, 7)

    def test_board_poll_pages_reports_the_cap(self):
        run = BoardFakeRun()
        self.assertEqual(backed_tracker(run).board_poll_pages, 5)

    def test_changes_reads_the_rest_feed(self):
        run = BoardFakeRun()
        run.add_rest(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100",
            [],
        )
        found, _ = backed_tracker(run).changes(REPO, None)
        self.assertEqual(found, [])

    def test_write_still_sends_the_text_mutation(self):
        from tests.test_board_writes import script_item as script_poll_item
        from tests.test_board_writes import script_mutation

        run = BoardFakeRun()
        script_schema(run)
        script_poll_item(run, 7)
        script_mutation(run)
        backed_tracker(run).write(REPO, 7, "agent", "agent-1")
        self.assertEqual(len(run.graphql_variables("BoardWriteText")), 1)

    def test_item_carries_the_rest_issue_url(self):
        run = BoardFakeRun()
        script_schema(run)
        script_item(run, 7)
        rest_issue(run, 7, repo=REPO)
        found = backed_tracker(run).item(REPO, 7)
        self.assertEqual(found.url, "https://example.com/acme/app/7")


class BackedEnsureTest(unittest.TestCase):
    """A board repo bootstraps labels through the same REST adapter call."""

    def test_ensure_runs_the_rest_label_calls(self):
        calls = []

        def run(args, **kwargs):
            calls.append(list(args))
            if list(args) == ["api", f"repos/{REPO}/labels?per_page=100&page=1"]:
                return "[]"
            if list(args[:4]) == ["api", "--method", "POST", f"repos/{REPO}/labels"]:
                return "{}"
            raise AssertionError(f"unexpected gh call {args!r}")

        report = backed_tracker(run).ensure_labels(REPO)
        self.assertEqual(report.created, tuple(label.name for label in iface.BOOTSTRAP_LABELS))
        self.assertEqual(
            len([call for call in calls if "--method" in call]),
            len(iface.BOOTSTRAP_LABELS),
        )


class RestBudgetTest(unittest.TestCase):
    """The pass's own REST spend: counted, capped, carried to the next pass.

    The budget wraps one pass's tracker runners. Each REST call counts
    one; GraphQL never counts (the pressure is REST). Past the cap the
    wrapper raises ``RestBudgetSpent`` (a ``TrackerError``, so every
    existing per-call handler stops its step and carries the rest to
    the next pass) instead of spending.
    """

    def test_rest_calls_count_one_each(self):
        budget = trackers.RestBudget(3)
        calls = []

        def run(args):
            calls.append(list(args))
            return "{}"

        wrapped = budget.wrap(run)
        wrapped(["api", "repos/acme/app"])
        wrapped(["api", "repos/acme/app/issues/1"])
        self.assertEqual(budget.spent, 2)
        self.assertFalse(budget.exhausted)
        self.assertEqual(len(calls), 2)

    def test_graphql_calls_never_count(self):
        budget = trackers.RestBudget(1)
        wrapped = budget.wrap(lambda args: "{}")
        wrapped(["api", "graphql", "-f", "query={ viewer { login } }"])
        self.assertEqual(budget.spent, 0)
        self.assertFalse(budget.exhausted)

    def test_board_graphql_counts_when_opted_in(self):
        budget = trackers.RestBudget(2)
        calls = []

        def run(args, **kwargs):
            calls.append(list(args))
            return "{}"

        wrapped = budget.wrap(run, count_graphql=True)
        wrapped(["api", "graphql", "-f", "query={ viewer { login } }"])
        wrapped(["api", "repos/acme/app"])
        self.assertEqual(budget.spent, 2)
        self.assertTrue(budget.exhausted)
        self.assertEqual(len(calls), 2)

    def test_opted_in_graphql_still_caps(self):
        budget = trackers.RestBudget(1)
        wrapped = budget.wrap(lambda args: "{}", count_graphql=True)
        wrapped(["api", "graphql", "-f", "query={ viewer { login } }"])
        self.assertTrue(budget.exhausted)
        with self.assertRaises(trackers.RestBudgetSpent):
            wrapped(["api", "graphql", "-f", "query={ viewer { login } }"])

    def test_past_the_cap_the_wrapper_raises_instead_of_spending(self):
        budget = trackers.RestBudget(1)
        calls = []

        def run(args):
            calls.append(list(args))
            return "{}"

        wrapped = budget.wrap(run)
        wrapped(["api", "repos/acme/app"])
        self.assertTrue(budget.exhausted)
        with self.assertRaises(trackers.RestBudgetSpent) as caught:
            wrapped(["api", "repos/acme/app"])
        self.assertIn("cap 1", str(caught.exception))
        self.assertEqual(budget.spent, 1)
        self.assertEqual(len(calls), 1)

    def test_the_stop_signal_carries_through_existing_handlers(self):
        self.assertTrue(issubclass(trackers.RestBudgetSpent, iface.TrackerError))
        self.assertFalse(issubclass(trackers.RestBudgetSpent, iface.TrackerRateLimited))

    def test_a_non_positive_cap_is_a_configuration_error(self):
        for bad in (0, -3, True, "10"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    trackers.RestBudget(bad)  # ty: ignore[invalid-argument-type]

    def test_selected_run_counts_board_graphql_on_gh_runner(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(3, project="blue")
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(gh, "run", side_effect=fake_run):
                run = trackers._selected_run("board", object(), rest_budget=budget)
        run(["api", "graphql", "-f", "query={ viewer { login } }"])
        self.assertEqual(budget.spent, 1)
        self.assertEqual(len(calls), 1)

    def test_selected_run_counts_labels_rest_on_gh_runner(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(1, project="blue")
        calls = []

        def paced(args, **kwargs):
            calls.append(list(args))
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                run = trackers._selected_run("labels", object(), rest_budget=budget)
        run(["api", "repos/acme/app/issues"])
        self.assertEqual(budget.spent, 1)
        with self.assertRaises(trackers.RestBudgetSpent):
            run(["api", "repos/acme/app/issues"])
        self.assertEqual(len(calls), 1)

    def test_selected_run_counts_board_graphql_on_transport(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(3, project="blue")
        calls = []

        def carried(args, *rest, **kwargs):
            calls.append(list(args))
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            run = trackers._selected_run("board", object(), carried=carried, rest_budget=budget)
        run(["api", "graphql", "-f", "query={ viewer { login } }"], paced=True)
        self.assertEqual(budget.spent, 1)
        self.assertEqual(len(calls), 1)

    def test_selected_run_leaves_labels_graphql_uncounted(self):
        from korapy.github import transport as ghtransport

        budget = trackers.RestBudget(3, project="blue")
        calls = []

        def carried(args, *rest, **kwargs):
            calls.append(list(args))
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            run = trackers._selected_run("labels", object(), carried=carried, rest_budget=budget)
        with mock.patch.object(gh, "_pacer", return_value=FakePacer()):
            run(["api", "graphql", "-f", "query={ viewer { login } }"])
        self.assertEqual(budget.spent, 0)
        self.assertEqual(len(calls), 1)


class RecordingPacer:
    """A bucket double that records the class of every acquire."""

    def __init__(self):
        self.priorities = []

    def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
        self.priorities.append(priority)

    def cooldown(self, seconds):
        return None


class AgentPriorityWiringTest(unittest.TestCase):
    """Verb forge and tracker calls draw the agent share.

    The ``korapy github`` verbs spend the reserve the loop's own reads
    stop at, so a productive call never loses to bookkeeping reads.
    Each wiring below is pinned end to end: one public call into a
    recording bucket asserts ``AGENT_PRIORITY`` reaches ``acquire``.
    """

    def drive(self, call, payload):
        from korapy.github import transport as ghtransport

        pacer = RecordingPacer()
        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(gh, "_pacer", return_value=pacer):
                with mock.patch.object(gh, "run", return_value=json.dumps(payload)):
                    call()
        return pacer.priorities

    def test_verb_forge_draws_the_agent_share(self):
        self.assertEqual(
            self.drive(
                lambda: trackers.production_forge().repo_exists("acme/app"),
                payload={},
            ),
            [gh.AGENT_PRIORITY],
        )

    def test_verb_tracker_draws_the_agent_share(self):
        self.assertEqual(
            self.drive(
                lambda: trackers.production_tracker().item("acme/app", 7),
                payload=item_payload(7),
            ),
            [gh.AGENT_PRIORITY],
        )

    def test_http_verb_forge_draws_the_agent_share(self):
        from korapy.github import transport as ghtransport

        calls = []

        class FakeTransport:
            def __call__(self, args, **kwargs):
                calls.append(list(args))
                return "{}"

        pacer = RecordingPacer()
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=FakeTransport()):
                with mock.patch.object(gh, "_pacer", return_value=pacer):
                    trackers.production_forge().repo_exists("acme/app")
        self.assertEqual(calls, [["api", "repos/acme/app"]])
        self.assertEqual(pacer.priorities, [gh.AGENT_PRIORITY])

    def test_http_verb_tracker_draws_the_agent_share(self):
        from korapy.github import transport as ghtransport

        pacer = RecordingPacer()
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(
                ghtransport,
                "HttpTransport",
                return_value=lambda args, **kwargs: json.dumps(item_payload(7)),
            ):
                with mock.patch.object(gh, "_pacer", return_value=pacer):
                    trackers.production_tracker().item("acme/app", 7)
        self.assertEqual(pacer.priorities, [gh.AGENT_PRIORITY])

    def test_verb_rate_limit_draws_the_agent_share(self):
        self.assertEqual(
            self.drive(
                trackers.production_rate_limit,
                payload={
                    "resources": {
                        "core": {"limit": 5000, "remaining": 4999, "reset": 1700000600},
                        "graphql": {"limit": 5000, "remaining": 99, "reset": 1700000900},
                    }
                },
            ),
            [gh.AGENT_PRIORITY],
        )

    def test_paced_runner_defaults_to_the_loop_class(self):
        seen = []

        def paced(args, **kwargs):
            seen.append(kwargs.get("priority"))
            return "{}"

        run = trackers._paced_over(lambda args, **kwargs: "{}")
        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            run(["api", "x"])
        self.assertEqual(seen, [gh.LOOP_PRIORITY])

    def test_paced_runner_honors_a_per_call_priority(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        run = trackers._paced_over(lambda args, **kwargs: "{}")
        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            run(["api", "x"], priority=gh.AGENT_PRIORITY)
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_paced_runner_forwards_extra_keywords(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        run = trackers._paced_over(lambda args, **kwargs: "{}")
        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            run(["api", "x"], budget_s=5)
        self.assertEqual(seen.get("budget_s"), 5)
        self.assertEqual(seen.get("priority"), gh.LOOP_PRIORITY)

    def test_selected_run_honors_an_explicit_agent_priority(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                run = trackers._selected_run("labels", object(), priority=gh.AGENT_PRIORITY)
        run(["api", "repos/acme/app/issues"])
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_selected_run_defaults_to_the_loop_class(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                run = trackers._selected_run("labels", object())
        run(["api", "repos/acme/app/issues"])
        self.assertEqual(seen.get("priority"), gh.LOOP_PRIORITY)

    def test_selected_run_board_mode_ignores_an_explicit_agent_priority(self):
        from korapy.github import transport as ghtransport

        carried = lambda args, **kwargs: "{}"  # noqa: E731 - one-line test fake
        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            run = trackers._selected_run(
                "board", object(), carried=carried, priority=gh.AGENT_PRIORITY
            )
        self.assertIs(run, carried)

    def test_selected_run_board_mode_without_http_ignores_an_explicit_agent_priority(self):
        from korapy.github import transport as ghtransport

        with mock.patch.object(ghtransport, "http_selected", return_value=False):
            run = trackers._selected_run("board", object(), priority=gh.AGENT_PRIORITY)
        self.assertIsNone(run)


class CallerTagWiringTest(unittest.TestCase):
    """Each production runner tags its own caller.

    The drive loop's reads keep the default `drive` tag while the
    `korapy github` verbs tag `github`, so `gh-calls` attributes each
    line to the caller that spent it.
    """

    def test_paced_runner_defaults_to_the_drive_caller(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        run = trackers._paced_over(lambda args, **kwargs: "{}")
        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            run(["api", "x"])
        self.assertEqual(seen.get("caller"), "drive")

    def test_paced_runner_threads_an_explicit_caller(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        run = trackers._paced_over(lambda args, **kwargs: "{}", caller="github")
        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            run(["api", "x"])
        self.assertEqual(seen.get("caller"), "github")

    def test_agent_runner_tags_github(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            trackers._agent_run(["api", "x"])
        self.assertEqual(seen.get("caller"), "github")
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_verb_forge_tags_github(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            self.assertTrue(trackers.production_forge().repo_exists("acme/app"))
        self.assertEqual(seen.get("caller"), "github")

    def test_verb_tracker_tags_github(self):
        from tests.test_tracker import item_payload

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(item_payload(7))

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            item = trackers.production_tracker().item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "github")

    def test_http_verb_forge_tags_github(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, *, run, **kwargs):
            seen.update(kwargs)
            return run(args)

        def fake_transport(args, **kwargs):
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=fake_transport):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    self.assertTrue(trackers.production_forge().repo_exists("acme/app"))
        self.assertEqual(seen.get("caller"), "github")
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_http_verb_tracker_tags_github(self):
        from korapy.github import transport as ghtransport
        from tests.test_tracker import item_payload

        seen = {}

        def paced(args, *, run, **kwargs):
            seen.update(kwargs)
            return run(args)

        def fake_transport(args, **kwargs):
            return json.dumps(item_payload(7))

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=fake_transport):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    item = trackers.production_tracker().item("acme/app", 7)
        self.assertEqual(sorted(item.labels), ["priority:high", "ready"])
        self.assertEqual(seen.get("caller"), "github")
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_rate_limit_reader_tags_github(self):
        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return json.dumps(
                {
                    "resources": {
                        "core": {"remaining": 10, "reset": 9999999999},
                        "graphql": {"remaining": 10, "reset": 9999999999},
                    }
                }
            )

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            reading = trackers.production_rate_limit()
        self.assertEqual(reading["core"]["remaining"], 10)
        self.assertEqual(seen.get("caller"), "github")

    def test_production_forge_threads_an_explicit_caller(self):
        from tests.test_forge import threads_data

        seen = {}

        def paced(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
            forge = trackers.production_forge(caller="takeoff")
            self.assertTrue(forge.repo_exists("acme/app"))
        self.assertEqual(seen.get("caller"), "takeoff")

        gql = {}

        def fake_graphql(query, **kwargs):
            gql.update(kwargs)
            return threads_data(decision="APPROVED")

        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            threads = forge.review_threads("acme/app", 7)
        self.assertFalse(threads.change_requested)
        self.assertEqual(gql.get("caller"), "takeoff")

    def test_http_production_forge_threads_an_explicit_caller(self):
        from korapy.github import transport as ghtransport

        seen = {}

        def paced(args, *, run, **kwargs):
            seen.update(kwargs)
            return run(args)

        def fake_transport(args, **kwargs):
            return "{}"

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=fake_transport):
                with mock.patch.object(trackers, "paced_run_with_reset_wait", side_effect=paced):
                    forge = trackers.production_forge(caller="takeoff")
                    self.assertTrue(forge.repo_exists("acme/app"))
        self.assertEqual(seen.get("caller"), "takeoff")
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)


if __name__ == "__main__":
    unittest.main()
