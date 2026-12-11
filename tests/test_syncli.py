"""`korapy sync`: feed the board store from the tracker. Fakes only."""

import argparse
import io
import json
import os
import sqlite3
import tempfile
import unittest
from typing import Any
from unittest import mock

from korapy import board, cli, settings, sync, syncli, tracker
from tests.test_reponame import RecordingLock
from tests.test_tracker import FakeTracker, reading


REPO = "acme/app"
T0 = 1_800_000_100.0


class Proc:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeGit:
    """A git seam double: records calls, answers the origin lookup."""

    def __init__(self, stdout="git@github.com:acme/app.git\n", returncode=0):
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list = []

    def __call__(self, args, cwd):
        self.calls.append((list(args), cwd))
        return Proc(self.returncode, self.stdout)


def git_ok(url="git@github.com:acme/app.git\n"):
    return FakeGit(stdout=url)


def git_dead():
    return FakeGit(stdout="", returncode=1)


TOML = """\
[[repo]]
name = "app"
clone.path = "clone"
"""


class SyncRootCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-synccli-")
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML)
        self.store = board.open_store(os.path.join(self.root, "board.sqlite"))
        self.addCleanup(self.store.close)
        self.out = io.StringIO()
        self.err = io.StringIO()

    def run_sync(self, fake, names=(), git=None, **over):
        params = {
            "resync": False,
            "audit": None,
            "as_json": False,
            "tracker": fake,
            "store": self.store,
            "git": git if git is not None else git_ok(),
            "now": T0,
            "out": self.out,
            "err": self.err,
            "lock": RecordingLock(),
            "lock_path": "/state/drive.lock",
        }
        params.update(over)
        return syncli.sync_root(self.root, list(names), **params)


class ExitCodeTest(SyncRootCase):
    def test_synced_items_exit_0(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        code = self.run_sync(fake)
        self.assertEqual(code, 0)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.title, "Title")
        self.assertEqual(
            self.store.get_cursor(REPO, sync.CURSOR_NAME),
            tracker.format_cursor(T0),
        )

    def test_empty_feed_exits_1(self):
        self.assertEqual(self.run_sync(FakeTracker()), 1)

    def test_tracker_down_exits_3(self):
        fake = FakeTracker()
        fake.changes_error = "connection refused"
        self.assertEqual(self.run_sync(fake), 3)

    def test_rejected_read_exits_1(self):
        class RejectingTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        code = self.run_sync(RejectingTracker())
        self.assertEqual(code, 1)
        self.assertIn("tracker rejected", self.err.getvalue())

    def test_rejected_resync_exits_1(self):
        class RejectingTracker(FakeTracker):
            def items(self, repo):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        code = self.run_sync(RejectingTracker(), resync=True)
        self.assertEqual(code, 1)
        self.assertIn("tracker rejected", self.err.getvalue())

    def test_refused_plus_unreachable_exits_3(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n'
                '[[repo]]\nname = "lib"\ntracker.repo = "acme/lib"\n'
            )

        class MixedTracker(FakeTracker):
            def changes(self, repo, cursor):
                if repo == "acme/app":
                    raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")
                raise tracker.TrackerError("connection refused")

        code = self.run_sync(MixedTracker())
        self.assertEqual(code, 3)
        self.assertIn("tracker rejected", self.err.getvalue())
        self.assertIn("connection refused", self.err.getvalue())

    def test_rejected_board_schema_exits_1_and_keeps_cursor(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\ntracker.variant = "board"\n'
            )
        old = tracker.format_cursor(T0 - 100)
        self.store.set_cursor(REPO, sync.BOARD_CURSOR_NAME, old)

        class RejectingBoardTracker(FakeTracker):
            board_poll_pages = 5

            def board_schema(self):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

            def poll(self, schema, *, after=None, max_pages=5, stored=None):
                return [], None

        code = self.run_sync(RejectingBoardTracker())
        self.assertEqual(code, 1)
        self.assertIn("tracker rejected", self.err.getvalue())
        self.assertEqual(self.store.get_cursor(REPO, sync.BOARD_CURSOR_NAME), old)

    def test_broken_schema_age_setting_exits_4_not_3(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\ntracker.variant = "board"\n'
            )

        class BoardTracker(FakeTracker):
            board_poll_pages = 5

            def board_schema(self):
                raise AssertionError("the broken setting fails before any schema read")

            def poll(self, schema, *, after=None, max_pages=5, stored=None):
                raise AssertionError("the broken setting fails before any poll")

        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            code = self.run_sync(BoardTracker())
        self.assertEqual(code, 4)
        self.assertIn("KORAPY_BOARD_SCHEMA_MAX_AGE_S", self.err.getvalue())

    def test_board_step_schema_age_failure_exits_4_not_3(self):
        # The schema-age read itself fails (the earlier settings reads
        # passed): the board step propagates the configuration error
        # and the pass refuses instead of logging an outage line.
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\ntracker.variant = "board"\n'
            )

        class BoardTracker(FakeTracker):
            board_poll_pages = 5

            def board_schema(self):
                raise AssertionError("the patched limit fails before any schema read")

            def poll(self, schema, *, after=None, max_pages=5, stored=None):
                return [], None

        with mock.patch.object(
            sync,
            "schema_max_age_limit",
            side_effect=settings.SettingsError("board.schema_max_age_s is broken"),
        ):
            code = self.run_sync(BoardTracker())
        self.assertEqual(code, 4)
        self.assertIn("board.schema_max_age_s", self.err.getvalue())

    def test_partial_errors_still_exit_0(self):
        fake = FakeTracker(
            [
                reading(number=1, updated_at=T0 - 50),
                reading(number=2, updated_at=T0),
            ]
        )
        fake.items_break_after = 1
        code = self.run_sync(fake, resync=True)
        self.assertEqual(code, 0)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.number, 1)

    def test_total_resync_failure_exits_3(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        fake.items_break_after = 0
        self.assertEqual(self.run_sync(fake, resync=True), 3)

    def corrupt(self, number):
        raw = sqlite3.connect(os.path.join(self.root, "board.sqlite"))
        try:
            raw.execute(
                "UPDATE items SET extra=? WHERE repo=? AND number=?",
                ("{{{broken", REPO, number),
            )
            raw.commit()
        finally:
            raw.close()

    def seed(self, number, **over):
        params: dict[str, Any] = {
            "repo": REPO,
            "number": number,
            "kind": "issue",
            "title": "Title",
            "body": "Body",
            "state": "open",
            "author": "acme",
            "labels": [],
            "priority": "",
            "assignees": [],
            "url": "",
            "tracker_updated_at": T0 - 100,
            "from_fork": False,
        }
        params.update(over)
        self.store.upsert_item(board.Item(**params), operators=["acme"], now=T0 - 100)

    def test_corrupt_only_sync_exits_4_naming_the_row(self):
        self.seed(1)
        self.corrupt(1)
        fake = FakeTracker([reading(number=1, author="acme", updated_at=T0)])
        self.assertEqual(self.run_sync(fake), 4)
        self.assertIn(f"{REPO}#1", self.err.getvalue())

    def test_corrupt_only_resync_exits_4(self):
        self.seed(1)
        self.corrupt(1)
        fake = FakeTracker([reading(number=1, author="acme", updated_at=T0)])
        self.assertEqual(self.run_sync(fake, resync=True), 4)
        self.assertIn(f"{REPO}#1", self.err.getvalue())

    def test_partial_corruption_still_exits_0(self):
        self.seed(1)
        self.seed(2)
        self.corrupt(1)
        fake = FakeTracker(
            [
                reading(number=1, author="acme", updated_at=T0),
                reading(number=2, author="acme", updated_at=T0),
            ]
        )
        self.assertEqual(self.run_sync(fake), 0)
        self.assertIn(f"{REPO}#1", self.err.getvalue())

    def test_tracker_outage_plus_corrupt_row_exits_4_with_both_lines(self):
        # Exit precedence: with nothing synced, the store check runs
        # first, so a pass holding both a tracker failure and a corrupt
        # row exits 4 rather than 3. Both lines still print to stderr.
        self.seed(1)
        self.corrupt(1)
        fake = FakeTracker(
            [
                reading(number=1, author="acme", updated_at=T0),
                reading(number=2, author="acme", updated_at=T0),
            ]
        )
        fake.items_break_after = 1
        self.assertEqual(self.run_sync(fake, resync=True), 4)
        err = self.err.getvalue()
        self.assertIn(f"{REPO}#1", err)
        self.assertIn("page error", err)

    def test_unknown_repo_exits_4(self):
        self.assertEqual(self.run_sync(FakeTracker(), names=["nope"]), 4)

    def test_no_repo_entries_exits_4(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("")
        self.assertEqual(self.run_sync(FakeTracker()), 4)

    def test_default_sync_audits_the_rows_the_feed_skipped(self):
        # Like the loop pass: an item the feed skipped still heals
        # through the rolling audit, without a manual --audit run. The
        # healing re-read does not count as synced, so the pass exits 1.
        self.seed(1)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker(
            [reading(number=1, author="acme", state="closed", updated_at=T0)]
        )
        self.assertEqual(self.run_sync(fake), 1)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.state, "closed")
        self.assertIn(("item", REPO, 1), fake.calls)

    def test_seeded_idle_pass_exits_1_while_the_audit_rereads(self):
        # A clean idle pass over a seeded store: the feed delivers
        # nothing new, the rolling audit re-reads the healthy row, and
        # the pass still exits 1 because audit re-reads never count.
        self.seed(1)
        self.store.set_cursor(REPO, sync.CURSOR_NAME, tracker.format_cursor(T0))
        fake = FakeTracker([reading(number=1, author="acme", updated_at=T0 - 100)])
        self.assertEqual(self.run_sync(fake), 1)
        self.assertIn(("item", REPO, 1), fake.calls)
        self.assertEqual(self.err.getvalue(), "")

    def test_rolling_audit_cap_is_a_setting(self):
        # The project file tunes the rolling audit: at most the
        # configured rows re-read per pass, and 0 disables it.
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + "[sync]\naudit_per_pass = 1\n")
        for number in (1, 2, 3):
            self.seed(number)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker(
            [reading(number=number, author="acme", updated_at=T0) for number in (1, 2, 3)]
        )
        self.assertEqual(self.run_sync(fake), 1)
        reread = [call for call in fake.calls if call[0] == "item"]
        self.assertEqual(len(reread), 1)

    def test_rolling_audit_zero_disables_the_reread(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + "[sync]\naudit_per_pass = 0\n")
        self.seed(1)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker([reading(number=1, author="acme", updated_at=T0)])
        self.assertEqual(self.run_sync(fake), 1)
        self.assertFalse([call for call in fake.calls if call[0] == "item"])

    def test_broken_rolling_audit_setting_exits_4(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + '[sync]\naudit_per_pass = "many"\n')
        self.assertEqual(self.run_sync(FakeTracker()), 4)
        self.assertIn("sync.audit_per_pass", self.err.getvalue())

    def test_default_sync_skips_audit_when_the_feed_failed(self):
        self.seed(1)
        fake = FakeTracker([reading(number=1, author="acme", updated_at=T0)])
        fake.changes_error = "connection refused"
        self.assertEqual(self.run_sync(fake), 3)
        self.assertFalse([call for call in fake.calls if call[0] == "item"])

    def test_failing_audit_is_reported_without_failing_the_pass(self):
        # The rolling audit is best-effort: a row the tracker no longer
        # knows is one audit line on stderr, never a sync error, so an
        # empty pass still exits 1 instead of 3.
        self.seed(1)
        fake = FakeTracker()
        fake.item_errors[(REPO, 1)] = tracker.TrackerError("tracker unreachable: gone")
        self.assertEqual(self.run_sync(fake), 1)
        self.assertIn(f"{REPO}#1", self.err.getvalue())


class WiringTest(SyncRootCase):
    def test_tracker_repo_setting_skips_origin(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + 'tracker.repo = "acme/other"\n')
        git = git_ok()
        fake = FakeTracker([reading(repo="acme/other", number=1, updated_at=T0)])
        code = self.run_sync(fake, git=git)
        self.assertEqual(code, 0)
        self.assertEqual(git.calls, [])
        row, _ = self.store.item("acme/other", 1, now=T0)
        self.assertIsNotNone(row)

    def test_origin_fallback_names_tracker_repo(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        self.assertEqual(self.run_sync(fake), 0)

    def test_missing_origin_exits_4(self):
        self.assertEqual(self.run_sync(FakeTracker(), git=git_dead()), 4)
        self.assertIn("origin", self.err.getvalue())

    def test_operators_default_to_owner_only(self):
        fake = FakeTracker(
            [
                reading(number=1, author="acme", updated_at=T0),
                reading(number=2, author="mallory", updated_at=T0),
            ]
        )
        self.assertEqual(self.run_sync(fake), 0)
        owned, _ = self.store.item(REPO, 1, now=T0)
        self.assertFalse(owned.external)
        stranger, _ = self.store.item(REPO, 2, now=T0)
        self.assertTrue(stranger.external)

    def test_operators_setting_names_trusted_logins(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + 'tracker.operators = ["mallory"]\n')
        fake = FakeTracker([reading(number=2, author="mallory", updated_at=T0)])
        self.assertEqual(self.run_sync(fake), 0)
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertFalse(row.external)

    def test_resync_marks_absent_dirty(self):
        self.store.upsert_item(
            board.Item(repo=REPO, number=5, tracker_updated_at=T0 - 200, author="acme"),
            operators=["acme"],
            now=T0 - 200,
        )
        fake = FakeTracker([reading(number=1, author="acme", updated_at=T0)])
        self.assertEqual(self.run_sync(fake, resync=True), 0)
        row, _ = self.store.item(REPO, 5, now=T0)
        self.assertEqual(row.confidence, board.DIRTY)

    def test_resync_conflict_prints_on_stderr_without_changing_exit(self):
        self.store.upsert_item(
            board.Item(repo=REPO, number=1, tracker_updated_at=T0 - 200, author="acme"),
            operators=["acme"],
            now=T0 - 200,
        )
        self.store.claim(REPO, 1, "agent-1", "host-1", now=T0 - 100)
        fake = FakeTracker([reading(number=1, author="acme", agent="agent-2", updated_at=T0)])
        self.assertEqual(self.run_sync(fake, resync=True), 0)
        self.assertIn(f"{REPO}#1: store=agent-1 tracker=agent-2", self.err.getvalue())

    def test_resync_conflict_appears_in_json(self):
        self.store.upsert_item(
            board.Item(repo=REPO, number=1, tracker_updated_at=T0 - 200, author="acme"),
            operators=["acme"],
            now=T0 - 200,
        )
        self.store.claim(REPO, 1, "agent-1", "host-1", now=T0 - 100)
        fake = FakeTracker([reading(number=1, author="acme", agent="agent-2", updated_at=T0)])
        self.assertEqual(self.run_sync(fake, resync=True, as_json=True), 0)
        doc = json.loads(self.out.getvalue())
        self.assertEqual(
            doc["repos"]["app"]["conflicts"],
            [f"{REPO}#1: store=agent-1 tracker=agent-2"],
        )

    def test_resync_runs_the_rolling_audit(self):
        # An update landing inside the resync listing window is missed
        # by the listing, so the same bounded rolling audit re-reads
        # the row in the same pass instead of waiting for the next one.
        self.store.upsert_item(
            board.Item(repo=REPO, number=1, tracker_updated_at=T0 - 200, author="acme"),
            operators=["acme"],
            now=T0 - 200,
        )

        class ListingLagsTracker(FakeTracker):
            def items(self, repo):
                yield reading(number=1, author="acme", updated_at=T0 - 100)

        fake = ListingLagsTracker([reading(number=1, author="acme", title="Healed", updated_at=T0)])
        self.assertEqual(self.run_sync(fake, resync=True), 0)
        self.assertIn(("item", REPO, 1), fake.calls)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.title, "Healed")

    def test_audit_rereads_only_limit(self):
        for number in (1, 2, 3):
            self.store.upsert_item(
                board.Item(
                    repo=REPO,
                    number=number,
                    tracker_updated_at=T0 - 200,
                    author="acme",
                ),
                operators=["acme"],
                now=T0 - 200 + number,
            )
        fake = FakeTracker(
            [reading(number=number, author="acme", updated_at=T0) for number in (1, 2, 3)]
        )
        self.assertEqual(self.run_sync(fake, audit=2), 0)
        self.assertEqual(len(fake.calls), 2)

    def test_json_output_parses(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        self.assertEqual(self.run_sync(fake, as_json=True), 0)
        doc = json.loads(self.out.getvalue())
        # The feed applies the row once; the rolling audit re-reads it
        # under its own key, never counted as synced.
        self.assertEqual(doc["repos"]["app"]["seen"], 1)
        self.assertEqual(doc["repos"]["app"]["audit_seen"], 1)
        self.assertEqual(doc["repos"]["app"]["errors"], [])
        self.assertEqual(doc["seen"], 1)
        self.assertEqual(doc["audit_seen"], 1)

    def test_json_reports_tracker_errors(self):
        fake = FakeTracker()
        fake.changes_error = "connection refused"
        self.assertEqual(self.run_sync(fake, as_json=True), 3)
        doc = json.loads(self.out.getvalue())
        self.assertEqual(doc["seen"], 0)
        self.assertTrue(doc["repos"]["app"]["errors"])


class OperatorDisagreementTest(unittest.TestCase):
    """The shared-tracker operator judge names both sides.

    Pure over plain claims: two entries mapping one tracker repo
    with different operator sets disagree, and the problem names
    the repo and both sides. Order, case and repeats never count.
    Two entries in one project name the entries, not the project
    twice; entries across projects name both projects.
    """

    def test_no_claims_agree(self):
        self.assertIsNone(syncli.operator_disagreement([]))

    def test_a_single_claim_is_unaffected(self):
        self.assertIsNone(syncli.operator_disagreement([("blue", "app", REPO, ["bot"])]))

    def test_matching_operators_on_one_tracker_agree(self):
        claims = [("blue", "app", REPO, ["bot"]), ("green", "app", REPO, ["bot"])]
        self.assertIsNone(syncli.operator_disagreement(claims))

    def test_order_case_and_repeats_do_not_count_as_a_disagreement(self):
        claims = [
            ("blue", "app", REPO, ["Bot", "alice"]),
            ("green", "app", REPO, ["alice", "bot", "bot"]),
        ]
        self.assertIsNone(syncli.operator_disagreement(claims))

    def test_different_repos_never_share_operators(self):
        claims = [("blue", "app", REPO, ["bot"]), ("green", "app", "acme/other", ["bot"])]
        self.assertIsNone(syncli.operator_disagreement(claims))

    def test_clashing_operators_across_projects_name_both_projects(self):
        problem = syncli.operator_disagreement(
            [("blue", "app", REPO, ["bot"]), ("green", "app", REPO, ["other"])]
        )
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("blue", problem)
        self.assertIn("green", problem)
        self.assertIn(REPO, problem)

    def test_clashing_operators_inside_one_project_name_both_entries(self):
        problem = syncli.operator_disagreement(
            [("blue", "app", REPO, ["bot"]), ("blue", "other", REPO, ["other"])]
        )
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("blue", problem)
        self.assertIn("app", problem)
        self.assertIn("other", problem)
        self.assertIn(REPO, problem)
        self.assertNotIn('"blue" and "blue"', problem)


class HoldLabelDisagreementTest(unittest.TestCase):
    """The shared-tracker hold-label judge names both sides.

    Pure over plain claims: two projects mapping one tracker repo
    with different `board.hold_label` values disagree, and the
    problem names both projects, the repo and both values. Anything
    else agrees.
    """

    def test_no_claims_agree(self):
        self.assertIsNone(syncli.hold_label_disagreement([]))

    def test_a_single_project_is_unaffected(self):
        self.assertIsNone(syncli.hold_label_disagreement([("blue", REPO, "paused")]))

    def test_matching_labels_on_one_tracker_agree(self):
        claims = [("blue", REPO, "paused"), ("green", REPO, "paused")]
        self.assertIsNone(syncli.hold_label_disagreement(claims))

    def test_different_repos_never_share_a_label(self):
        claims = [("blue", REPO, "paused"), ("green", "acme/other", "hold")]
        self.assertIsNone(syncli.hold_label_disagreement(claims))

    def test_clashing_labels_name_both_projects_and_both_values(self):
        problem = syncli.hold_label_disagreement(
            [("blue", REPO, "paused"), ("green", REPO, "hold")]
        )
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("blue", problem)
        self.assertIn("green", problem)
        self.assertIn(REPO, problem)
        self.assertIn("paused", problem)
        self.assertIn("hold", problem)


class ParserTest(unittest.TestCase):
    def test_sync_is_wired_with_expected_flags(self):
        args = cli.build_parser().parse_args(["sync"])
        self.assertEqual(args.func.__name__, "cmd_sync")
        self.assertEqual(args.repo, [])
        self.assertFalse(args.resync)
        self.assertIsNone(args.audit)
        self.assertFalse(args.json)

    def test_resync_and_audit_are_exclusive(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["sync", "--resync", "--audit", "3"])

    def test_cmd_sync_without_root_exits_4(self):
        empty = tempfile.mkdtemp(prefix="korapy-sync-noroot-")
        self.addCleanup(lambda: os.rmdir(empty))
        namespace = argparse.Namespace(
            repo=[], resync=False, audit=None, json=False, func=syncli.cmd_sync
        )
        with mock.patch("os.getcwd", return_value=empty):
            self.assertEqual(syncli.cmd_sync(namespace), 4)

    def test_cmd_sync_rejects_bad_audit_limit(self):
        with tempfile.TemporaryDirectory(prefix="korapy-sync-root-") as root:
            with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write(TOML)
            namespace = argparse.Namespace(
                repo=[], resync=False, audit=0, json=False, func=syncli.cmd_sync
            )
            with mock.patch("os.getcwd", return_value=root):
                self.assertEqual(syncli.cmd_sync(namespace), 4)


class ProvidersTest(unittest.TestCase):
    def test_sync_registers_tracker_settings(self):
        self.assertIn("korapy.sync", settings.PROVIDERS)
        self.assertEqual(settings.REGISTRY["tracker.repo"].default, "")
        self.assertEqual(settings.REGISTRY["tracker.operators"].default, [])


class RepoOperatorsTest(SyncRootCase):
    def test_configured_operators_resolve_per_entry(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + 'tracker.operators = ["mallory"]\n')
        entries, problem = syncli.repo_operators(self.root, ["app"], git_ok())
        self.assertIsNone(problem)
        self.assertEqual(entries, {"app": ("acme/app", ["mallory"])})

    def test_missing_operators_default_to_the_owner(self):
        entries, problem = syncli.repo_operators(self.root, ["app"], git_ok())
        self.assertIsNone(problem)
        self.assertEqual(entries, {"app": ("acme/app", ["acme"])})

    def test_a_bad_entry_returns_the_problem(self):
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(TOML + 'tracker.repo = "not-a-repo"\n')
        entries, problem = syncli.repo_operators(self.root, ["app"], git_ok())
        self.assertIsNone(entries)
        self.assertIn("not-a-repo", problem)


class SyncLockTest(SyncRootCase):
    def run_locked(self, fake, lock, lock_path="/state/drive.lock", **over):
        return self.run_sync(fake, lock=lock, lock_path=lock_path, **over)

    def test_held_lock_exits_2_and_writes_nothing(self):
        from tests.test_reponame import HeldLock

        fake = FakeTracker([reading(number=1, updated_at=T0)])
        code = self.run_locked(fake, HeldLock())
        self.assertEqual(code, 2)
        self.assertIn("another drive pass", self.err.getvalue())
        self.assertIn("/state/drive.lock", self.err.getvalue())
        found, _ = self.store.item(REPO, 1, now=T0)
        self.assertIsNone(found)
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))

    def test_sync_writes_run_under_the_lock(self):
        from tests.test_reponame import RecordingLock

        rec = RecordingLock()
        seen = {}

        class WatchingTracker(FakeTracker):
            def changes(self, repo, cursor):
                seen["held"] = rec.held
                return super().changes(repo, cursor)

        code = self.run_locked(WatchingTracker([reading(number=1, updated_at=T0)]), rec)
        self.assertEqual(code, 0)
        self.assertTrue(seen.get("held"))
        self.assertEqual(rec.paths, ["/state/drive.lock"])

    def test_missing_lock_fails_closed(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        code = self.run_locked(fake, None)
        self.assertEqual(code, 4)
        self.assertIn("lock", self.err.getvalue())
        found, _ = self.store.item(REPO, 1, now=T0)
        self.assertIsNone(found)

    def test_lock_setup_failure_exits_4(self):
        from korapy import drive

        class BrokenLock:
            def __call__(self, path):
                raise drive.LockError(f"cannot open the drive lock {path}: boom")

        fake = FakeTracker([reading(number=1, updated_at=T0)])
        code = self.run_locked(fake, BrokenLock())
        self.assertEqual(code, 4)
        self.assertIn("boom", self.err.getvalue())
        found, _ = self.store.item(REPO, 1, now=T0)
        self.assertIsNone(found)


class CmdSyncVerbShareTest(unittest.TestCase):
    """`korapy sync` builds its trackers on the agent share.

    The sync reads are productive operator calls, so one `cmd_sync`
    run into a recording factory asserts ``AGENT_PRIORITY`` reaches
    ``production_trackers`` instead of the drive default.
    """

    def test_cmd_sync_builds_verb_trackers_on_the_agent_share(self):
        import argparse

        from korapy import trackers
        from korapy.github import gh

        seen = {}
        entry = trackers.RepoTracker(
            name="app",
            tracker_repo="acme/app",
            operators=["alice"],
            variant="labels",
            tracker=FakeTracker([]),
        )

        def fake_trackers(root, names, **kwargs):
            seen.update(kwargs)
            return ({"app": entry}, None)

        args = argparse.Namespace(repo=[], resync=False, audit=None, json=False, push=False)
        store = mock.MagicMock()
        with mock.patch("korapy.settings.find_root", return_value="/ops"):
            with mock.patch("korapy.board.open_store", return_value=store):
                with mock.patch("korapy.settings.repo_names", return_value=["app"]):
                    with mock.patch(
                        "korapy.trackers.production_trackers", side_effect=fake_trackers
                    ):
                        with mock.patch.object(syncli, "sync_root", return_value=0):
                            with mock.patch(
                                "korapy.drivestate.lock_path", return_value="/tmp/test.lock"
                            ):
                                self.assertEqual(syncli.cmd_sync(args), 0)
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)


if __name__ == "__main__":
    unittest.main()
