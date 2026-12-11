"""The sync pass: feed the board store from the tracker. Fakes only."""

import os
import sqlite3
import tempfile
import unittest
from typing import Any
from unittest import mock
from korapy import board, drive, eligibility, policies, settings, sync, tracker
from tests.test_tracker import FakeTracker, reading


REPO = "acme/app"
T0 = 1_800_000_100.0


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-sync-")
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "board.sqlite")
        self.store = board.open_store(self.path)
        self.addCleanup(self.store.close)

    def stored(self, number, now=T0 - 100, **over: Any):
        params: dict[str, Any] = {"repo": REPO, "number": number}
        params.update(over)
        self.store.upsert_item(
            board.Item(
                repo=params.get("repo", REPO),
                number=params.get("number", number),
                kind=params.get("kind", "issue"),
                title=params.get("title", "Title"),
                body=params.get("body", "Body"),
                state=params.get("state", "open"),
                author=params.get("author", "alice"),
                labels=params.get("labels", []),
                priority=params.get("priority", ""),
                assignees=params.get("assignees", []),
                url=params.get("url", ""),
                tracker_updated_at=params.get("tracker_updated_at", T0 - 100),
                from_fork=params.get("from_fork", False),
            ),
            operators=["alice"],
            now=now,
        )


class SyncRepoTest(StoreCase):
    def test_incremental_sync_applies_changed_items_and_advances_cursor(self):
        fake = FakeTracker(
            [
                reading(number=1, updated_at=T0 - 50),
                reading(number=2, updated_at=T0),
            ]
        )
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.items_seen, 2)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        self.assertEqual(self.store.get_cursor(REPO, sync.CURSOR_NAME), result.cursor)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.title, "Title")
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(row.priority, "high")

    def test_empty_feed_changes_nothing(self):
        fake = FakeTracker()
        cursor = tracker.format_cursor(T0)
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=cursor)
        self.assertEqual(result, sync.SyncResult(0, cursor, (), (), ()))
        self.assertEqual(self.store.get_cursor(REPO, sync.CURSOR_NAME), cursor)

    def test_redelivery_is_idempotent(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        first = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        second = sync.sync_repo(
            self.store, fake, REPO, operators=["alice"], now=T0 + 10, cursor=first.cursor
        )
        self.assertEqual(second.items_seen, 1)
        self.assertEqual(second.errors, ())
        self.assertEqual(second.cursor, first.cursor)
        rows = self.store.items(repo=REPO)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].confidence, board.CONFIRMED)

    def test_page_error_keeps_rows_and_cursor(self):
        self.stored(1)
        before, _ = self.store.item(REPO, 1, now=T0)
        fake = FakeTracker([reading(number=2, updated_at=T0)])
        fake.changes_error = "page failed"
        cursor = tracker.format_cursor(T0 - 100)
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=cursor)
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.cursor, cursor)
        self.assertEqual(len(result.errors), 1)
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))
        after, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual((after.title, after.confidence), (before.title, before.confidence))
        self.assertIsNone(self.store.item(REPO, 2, now=T0)[0])

    def test_fork_lookup_failure_keeps_cursor_and_stores_nothing(self):
        from tests.test_tracker import FakeRun, item_payload

        from korapy.github import tracker as ghtracker

        gh = FakeRun()
        cursor = tracker.format_cursor(T0 - 100)
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100&since={cursor}",
            [
                item_payload(
                    9,
                    pull_request={},
                    updated_at=tracker.format_cursor(T0),
                )
            ],
        )
        gh.fail(f"repos/{REPO}/pulls/9")
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=cursor,
        )
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.cursor, cursor)
        self.assertEqual(len(result.errors), 1)
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])

    def test_deleted_fork_repo_syncs_as_external_and_advances_cursor(self):
        from tests.test_tracker import FakeRun, item_payload

        from korapy.github import tracker as ghtracker

        gh = FakeRun()
        cursor = tracker.format_cursor(T0 - 100)
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100&since={cursor}",
            [
                item_payload(
                    9,
                    pull_request={},
                    updated_at=tracker.format_cursor(T0),
                )
            ],
        )
        gh.add(f"repos/{REPO}/pulls/9", {"head": {"repo": None}})
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=cursor,
        )
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])
        snapshot = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertTrue(snapshot[(REPO, 9)].from_fork)
        self.assertTrue(snapshot[(REPO, 9)].external)

    def test_successful_pr_reading_heals_a_guessed_flag(self):
        self.stored(9, kind="pr", from_fork=True, tracker_updated_at=T0 - 100)
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertTrue(rows[(REPO, 9)].external)
        feed = FakeTracker(
            [reading(repo=REPO, number=9, kind="pr", from_fork=False, updated_at=T0)]
        )
        result = sync.sync_repo(self.store, feed, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.errors, ())
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertFalse(rows[(REPO, 9)].from_fork)
        self.assertFalse(rows[(REPO, 9)].external)

    def test_failed_lookup_keeps_a_correct_row_and_cursor(self):
        from tests.test_tracker import FakeRun, item_payload

        from korapy.github import tracker as ghtracker

        self.stored(9, kind="pr", from_fork=False, tracker_updated_at=T0 - 100)
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertFalse(rows[(REPO, 9)].external)
        gh = FakeRun()
        cursor = tracker.format_cursor(T0 - 100)
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100&since={cursor}",
            [item_payload(10, pull_request={}, updated_at=tracker.format_cursor(T0))],
        )
        gh.fail(f"repos/{REPO}/pulls/10")
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=cursor,
        )
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.cursor, cursor)
        self.assertEqual(len(result.errors), 1)
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertEqual(
            (rows[(REPO, 9)].title, rows[(REPO, 9)].from_fork, rows[(REPO, 9)].external),
            ("Title", False, False),
        )
        self.assertNotIn((REPO, 10), rows)

    def test_rejected_feed_is_refused_not_an_error(self):
        class RejectingTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        cursor = tracker.format_cursor(T0 - 100)
        result = sync.sync_repo(
            self.store, RejectingTracker(), REPO, operators=["alice"], now=T0, cursor=cursor
        )
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.cursor, cursor)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.refused), 1)
        self.assertIn(REPO, result.refused[0])
        self.assertTrue(result.read_refused)

    def test_rejected_board_poll_verifies_nothing(self):
        from tests.test_board_wiring import FakeBoardTracker

        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeBoardTracker(
            board_items=[],
            poll_error=tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)"),
        )
        result = sync.sync_board_repo(
            self.store,
            fake,
            fake.board_schema(),
            REPO,
            operators=["alice"],
            now=T0,
            max_pages=5,
        )
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.refused), 1)
        self.assertIn(REPO, result.refused[0])
        self.assertTrue(result.read_refused)

    def test_priority_flows_from_tracker_reading(self):
        fake = FakeTracker([reading(number=1, priority="urgent", updated_at=T0)])
        sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.priority, "urgent")

    def test_spent_rest_budget_stops_the_step_and_keeps_the_cursor(self):
        from korapy import trackers

        class SpentTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise trackers.RestBudgetSpent("rest budget spent (cap 1)")

        self.stored(1, tracker_updated_at=T0 - 100)
        cursor = tracker.format_cursor(T0 - 100)
        result = sync.sync_repo(
            self.store, SpentTracker(), REPO, operators=["alice"], now=T0, cursor=cursor
        )
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(result.cursor, cursor)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("rest budget spent", result.errors[0])
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))


class ExternalTest(StoreCase):
    def test_stranger_author_is_external(self):
        fake = FakeTracker([reading(number=1, author="mallory", updated_at=T0)])
        sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertTrue(row.external)

    def test_operator_author_is_not_external(self):
        fake = FakeTracker([reading(number=1, author="alice", updated_at=T0)])
        sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertFalse(row.external)

    def test_fork_pr_is_no_ticket_row_for_operator_author(self):
        # A pull request is never a ticket, not even hidden as an
        # external row: the sync stores its reading for the poll
        # snapshot, but no ticket row is ever visible for it.
        fake = FakeTracker(
            [reading(number=9, kind="pr", author="alice", from_fork=True, updated_at=T0)]
        )
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.errors, ())
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])
        self.assertEqual(self.store.items(repo=REPO), [])
        snapshot = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertTrue(snapshot[(REPO, 9)].from_fork)


class PullRequestSyncTest(StoreCase):
    """A pull request is a snapshot row, never a ticket: feed and resync
    readings are stored for the poll snapshot, while ticket readers,
    claims and the audit still select nothing for them."""

    def seed_legacy_pr(self, number=9):
        """One pre-fix row for a pull request, straight into the table."""
        self.store._conn.execute(
            "INSERT INTO items(repo, number, kind, title, body, state,"
            " author, labels, priority, assignees, url,"
            " tracker_updated_at, fetched_at, confidence, external, extra,"
            " from_fork)"
            " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                REPO,
                number,
                "pr",
                "Title 9",
                "Body 9",
                "open",
                "alice",
                '["ready"]',
                "high",
                "[]",
                "https://example.com/acme/app/9",
                T0 - 100,
                T0 - 100,
                board.CONFIRMED,
                0,
                "{}",
                0,
            ),
        )

    def row_count(self):
        return self.store._conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]

    def test_feed_pr_stores_a_snapshot_row_and_advances_cursor(self):
        # The bug shape: open, operator-authored, same-repo, ready.
        # The loop once offered exactly this row as a fresh start.
        # The reading is stored for the poll snapshot, but no ticket
        # row is ever visible for it.
        fake = FakeTracker(
            [
                reading(
                    number=9,
                    kind="pr",
                    author="alice",
                    labels=("ready",),
                    from_fork=False,
                    updated_at=T0,
                )
            ]
        )
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])
        self.assertEqual(self.store.items(repo=REPO), [])
        snapshot = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertEqual(snapshot[(REPO, 9)].kind, "pr")
        self.assertFalse(snapshot[(REPO, 9)].from_fork)

    def test_feed_issue_beside_pr_stores_only_the_issue(self):
        fake = FakeTracker(
            [
                reading(number=1, updated_at=T0 - 50),
                reading(number=9, kind="pr", author="alice", updated_at=T0),
            ]
        )
        sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(
            [(row.repo, row.number) for row in self.store.items(repo=REPO)], [(REPO, 1)]
        )

    def test_resync_pr_reading_stores_a_snapshot_row_and_adopts_no_claim(self):
        fake = FakeTracker(
            [reading(number=9, kind="pr", author="alice", agent="alice", updated_at=T0)]
        )
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.conflicts, ())
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])
        self.assertIsNone(self.store.claim_of(REPO, 9))
        snapshot = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertEqual(snapshot[(REPO, 9)].kind, "pr")

    def test_audit_skips_the_legacy_pr_row(self):
        # The audit enumerates visible rows only, so a legacy pull-request
        # row is ignored rather than re-read; feed or resync contact
        # drops it instead.
        self.seed_legacy_pr()
        fake = FakeTracker([reading(number=9, kind="pr", author="alice", updated_at=T0 - 100)])
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=10)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.store_errors, ())
        self.assertEqual(result.items_seen, 0)
        self.assertIsNone(self.store.item(REPO, 9, now=T0)[0])
        self.assertEqual(self.store.items(repo=REPO), [])

    def test_store_holding_only_a_pr_selects_nothing(self):
        self.stored(1)
        self.seed_legacy_pr()
        rows = eligibility.rows_from_items(self.store.items(repo=REPO))
        self.assertEqual(
            [(request.repo, request.number) for request in policies.basic(rows, now=T0)],
            [(REPO, 1)],
        )


class SeedForksSyncTest(StoreCase):
    """The sync primes a tracker's fork cache from the stored non-fork rows.

    A stored non-fork flag always came from a successful read, so a
    known same-repo pull request costs no ``pulls/{n}`` read even on
    a cold tracker with an empty cache. A stored fork flag may be a
    guess an old failed lookup stored, so the feed re-reads it live
    when the item is delivered again.
    """

    def test_sync_repo_seeds_known_non_forks_before_the_feed(self):
        from tests.test_tracker import FakeRun, item_payload

        from korapy.github import tracker as ghtracker

        self.stored(9, kind="pr", from_fork=False, tracker_updated_at=T0 - 100)
        gh = FakeRun()
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100",
            [
                item_payload(
                    9,
                    pull_request={},
                    updated_at=tracker.format_cursor(T0),
                )
            ],
        )
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=None,
        )
        self.assertEqual(result.errors, ())
        self.assertEqual([path for path in gh.paths() if path == f"repos/{REPO}/pulls/9"], [])
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertFalse(rows[(REPO, 9)].from_fork)

    def test_sync_repo_rereads_a_stored_fork_flag_live(self):
        from tests.test_tracker import FakeRun, item_payload, pull_payload

        from korapy.github import tracker as ghtracker

        self.stored(9, kind="pr", from_fork=True, tracker_updated_at=T0 - 100)
        gh = FakeRun()
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100",
            [
                item_payload(
                    9,
                    pull_request={},
                    updated_at=tracker.format_cursor(T0),
                )
            ],
        )
        gh.add(f"repos/{REPO}/pulls/9", pull_payload(9, fork=True))
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=None,
        )
        self.assertEqual(result.errors, ())
        self.assertEqual(
            [path for path in gh.paths() if path == f"repos/{REPO}/pulls/9"],
            [f"repos/{REPO}/pulls/9"],
        )
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertTrue(rows[(REPO, 9)].from_fork)
        self.assertTrue(rows[(REPO, 9)].external)

    def test_poisoned_flag_heals_on_the_next_successful_lookup(self):
        from tests.test_tracker import FakeRun, item_payload, pull_payload

        from korapy.github import tracker as ghtracker

        self.stored(9, kind="pr", from_fork=True, tracker_updated_at=T0 - 100)
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertTrue(rows[(REPO, 9)].external)
        gh = FakeRun()
        gh.add(
            f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page=100",
            [
                item_payload(
                    9,
                    pull_request={},
                    updated_at=tracker.format_cursor(T0),
                )
            ],
        )
        gh.add(f"repos/{REPO}/pulls/9", pull_payload(9, fork=False))
        result = sync.sync_repo(
            self.store,
            ghtracker.GithubTracker(gh),
            REPO,
            operators=["alice"],
            now=T0,
            cursor=None,
        )
        self.assertEqual(result.errors, ())
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        rows = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertFalse(rows[(REPO, 9)].from_fork)
        self.assertFalse(rows[(REPO, 9)].external)


class ResyncTest(StoreCase):
    def test_resync_upserts_everything_and_resets_cursor(self):
        fake = FakeTracker(
            [
                reading(number=1, updated_at=T0 - 50),
                reading(number=2, updated_at=T0),
            ]
        )
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.items_seen, 2)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        self.assertEqual(self.store.get_cursor(REPO, sync.CURSOR_NAME), result.cursor)

    def test_resync_marks_absent_items_dirty_and_keeps_rows(self):
        self.stored(1, title="Gone", tracker_updated_at=T0 - 200)
        fake = FakeTracker([reading(number=2, updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.title, "Gone")
        self.assertEqual(row.confidence, board.DIRTY)
        live, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(live.confidence, board.CONFIRMED)

    def test_resync_error_keeps_applied_and_marks_nothing_absent(self):
        self.stored(1, title="Old", tracker_updated_at=T0 - 200)
        self.stored(3, title="Later", tracker_updated_at=T0 - 200)
        fake = FakeTracker(
            [
                reading(number=2, title="New", updated_at=T0 - 50),
                reading(number=3, title="Fresh", updated_at=T0),
            ]
        )
        fake.items_break_after = 1
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(len(result.errors), 1)
        self.assertIsNone(result.cursor)
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(row.title, "New")
        for number in (1, 3):
            row, _ = self.store.item(REPO, number, now=T0)
            self.assertEqual(row.confidence, board.CONFIRMED)

    def test_resync_error_keeps_old_cursor_and_next_pass_delivers_rest(self):
        # A cut-short listing (a pacer refusal mid-walk reads the same
        # way: the listing raises halfway) never advances the cursor
        # past the unread items, so they arrive on the next pass
        # instead of sitting below an advanced cursor for good (#809).
        self.stored(1, title="Old", tracker_updated_at=T0 - 200)
        self.store.set_cursor(REPO, sync.CURSOR_NAME, tracker.format_cursor(T0 - 200))
        failing = FakeTracker(
            [
                reading(number=1, title="Old", updated_at=T0 - 200),
                reading(number=2, title="New", updated_at=T0 - 50),
                reading(number=3, title="Fresh", updated_at=T0),
            ]
        )
        failing.items_break_after = 2
        result = sync.resync_repo(self.store, failing, REPO, operators=["alice"], now=T0)
        self.assertEqual(len(result.errors), 1)
        self.assertEqual(result.cursor, tracker.format_cursor(T0 - 200))
        self.assertEqual(
            self.store.get_cursor(REPO, sync.CURSOR_NAME), tracker.format_cursor(T0 - 200)
        )
        whole = FakeTracker(
            [
                reading(number=1, title="Old", updated_at=T0 - 200),
                reading(number=2, title="New", updated_at=T0 - 50),
                reading(number=3, title="Fresh", updated_at=T0),
            ]
        )
        result = sync.resync_repo(self.store, whole, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.items_seen, 3)
        self.assertEqual(result.cursor, tracker.format_cursor(T0))
        row, _ = self.store.item(REPO, 3, now=T0)
        self.assertEqual(row.title, "Fresh")

    def test_resync_empty_listing_marks_everything_absent(self):
        self.stored(1)
        result = sync.resync_repo(self.store, FakeTracker(), REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.confidence, board.DIRTY)

    def test_rejected_listing_is_refused(self):
        class RejectingTracker(FakeTracker):
            def items(self, repo):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        self.stored(1)
        result = sync.resync_repo(self.store, RejectingTracker(), REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.refused), 1)
        self.assertIn(REPO, result.refused[0])
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.confidence, board.CONFIRMED)


class PacerCutSyncTest(StoreCase):
    """A pacer refusal mid-feed keeps the cursor; the next pass delivers.

    The feed's first page lists on the agent class (a first sync
    takes what it needs); when the bucket refuses the second page,
    the sync keeps its cursor and the unread items arrive next pass
    instead of sitting below an advanced cursor for good (#809).
    """

    def test_pacer_refusal_keeps_cursor_and_next_pass_delivers(self):
        import json as jsonlib

        from korapy.github import gh as ghmod
        from korapy.github import tracker as ghtracker
        from tests.test_tracker import item_payload

        per_page = ghtracker.PER_PAGE
        base = f"repos/{REPO}/issues?state=all&sort=updated&direction=asc&per_page={per_page}"
        first = [
            item_payload(number, updated_at=tracker.format_cursor(T0 + number))
            for number in range(1, per_page + 1)
        ]
        tail = [
            item_payload(
                per_page + 1,
                updated_at=tracker.format_cursor(T0 + per_page + 1),
            )
        ]
        refusal = (
            "loop share exhausted (1 points would dip into the "
            "30-point reserve kept for agent calls; shortfall 1 "
            "points, refill needs 1s); retry next pass"
        )
        priorities: list = []
        pages: dict = {base: first, base + "&page=2": ghmod.GhError("unavailable", refusal)}

        def run(args, priority="loop"):
            priorities.append(priority)
            answer = pages[args[1]]
            if isinstance(answer, Exception):
                raise answer
            return jsonlib.dumps(answer)

        adapter = ghtracker.GithubTracker(run)
        result = sync.sync_repo(self.store, adapter, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.items_seen, 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("loop share exhausted", result.errors[0])
        self.assertIsNone(result.cursor)
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))
        self.assertEqual(self.store.items(repo=REPO), [])
        # The cut happened on the agent class: the first sync takes
        # what it needs instead of failing at the loop reserve (both
        # the full first page and the refused second page).
        self.assertEqual(priorities, ["agent", "agent"])

        pages[base + "&page=2"] = tail
        result = sync.sync_repo(self.store, adapter, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.items_seen, per_page + 1)
        self.assertEqual(result.cursor, tracker.format_cursor(T0 + per_page + 1))
        self.assertEqual(self.store.get_cursor(REPO, sync.CURSOR_NAME), result.cursor)
        rows = self.store.items(repo=REPO)
        self.assertEqual(len(rows), per_page + 1)


class AuditTest(StoreCase):
    def test_audit_rereads_oldest_first(self):
        self.stored(1)
        # Row 2 verified most recently, so the limit-2 slice must skip
        # it for row 3: identical stamps would pass on the number
        # tiebreak without proving oldest-first order.
        self.stored(2, now=T0 - 50)
        self.stored(3)
        fake = FakeTracker(
            [
                reading(number=1, title="One", updated_at=T0),
                reading(number=2, title="Two", updated_at=T0),
                reading(number=3, title="Three", updated_at=T0),
            ]
        )
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=2)
        self.assertEqual(result.items_seen, 2)
        self.assertEqual(result.errors, ())
        self.assertEqual([call[1:] for call in fake.calls], [(REPO, 1), (REPO, 3)])
        for number, title in ((1, "One"), (3, "Three")):
            row, _ = self.store.item(REPO, number, now=T0)
            self.assertEqual(row.title, title)
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(row.title, "Title")

    def test_audit_isolates_a_failing_item(self):
        self.stored(1)
        self.stored(2)
        fake = FakeTracker(
            [
                reading(number=1, title="One", updated_at=T0),
                reading(number=2, title="Two", updated_at=T0),
            ]
        )
        fake.item_errors[(REPO, 1)] = "gone from tracker"
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=10)
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(len(result.errors), 1)
        self.assertIn(f"{REPO}#1", result.errors[0])
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(row.title, "Two")
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.title, "Title")

    def test_audit_zero_limit_reads_nothing(self):
        self.stored(1)
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=0)
        self.assertEqual(result, sync.SyncResult(0, None, (), (), ()))

    def test_audit_reports_a_rejected_item_as_refused(self):
        self.stored(1)
        self.stored(2)

        class RejectingTracker(FakeTracker):
            def item(self, repo, number):
                if number == 1:
                    raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")
                return super().item(repo, number)

        fake = RejectingTracker(
            [
                reading(number=1, title="One", updated_at=T0),
                reading(number=2, title="Two", updated_at=T0),
            ]
        )
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=10)
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.refused), 1)
        self.assertIn(f"{REPO}#1", result.refused[0])
        row, _ = self.store.item(REPO, 2, now=T0)
        self.assertEqual(row.title, "Two")


class ResyncAdoptionTest(StoreCase):
    def test_resync_on_empty_store_adopts_claim(self):
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "agent-1")
        self.assertEqual(row.confidence, board.CONFIRMED)
        self.assertEqual(self.store.outbox_rows(), [])

    def test_adopted_claim_uses_recovery_epoch(self):
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        with self.assertRaises(board.Claimed):
            self.store.release(REPO, 1, "agent-1", 3, now=T0 + 1)
        self.store.release(REPO, 1, "agent-1", int(T0), now=T0 + 1)
        row, _ = self.store.item(REPO, 1, now=T0 + 1)
        self.assertEqual(row.agent, "")

    def test_incremental_sync_never_adopts(self):
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "")

    def test_audit_never_adopts(self):
        self.stored(1)
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.audit_repo(self.store, fake, REPO, operators=["alice"], now=T0, limit=10)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "")

    def test_existing_claim_untouched_and_reported(self):
        self.stored(1)
        claim = self.store.claim(REPO, 1, "agent-1", "host-1", now=T0 - 50)
        fake = FakeTracker([reading(number=1, agent="agent-2", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.errors, ())
        self.assertEqual(result.conflicts, (f"{REPO}#1: store=agent-1 tracker=agent-2",))
        self.store.release(REPO, 1, "agent-1", claim.epoch, now=T0 + 1)

    def test_matching_claim_reports_no_conflict(self):
        self.stored(1)
        self.store.claim(REPO, 1, "agent-1", "host-1", now=T0 - 50)
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "agent-1")

    def test_queued_agent_write_blocks_adoption(self):
        self.stored(1)
        self.store.enqueue(REPO, 1, "agent", "agent-9", now=T0)
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "agent-9")

    def test_sent_agent_write_blocks_adoption(self):
        self.stored(1)
        row = self.store.enqueue(REPO, 1, "agent", "agent-9", now=T0 - 50)
        self.store.mark_sent(row.id)
        fake = FakeTracker([reading(number=1, agent="agent-1", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        held, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(held.agent, "")
        self.assertEqual(len(self.store.outbox_rows(state=board.SENT)), 1)

    def test_external_and_closed_items_are_not_adopted(self):
        self.stored(1, author="mallory")
        self.stored(2, state="closed")
        fake = FakeTracker(
            [
                reading(number=1, author="mallory", agent="agent-1", updated_at=T0),
                reading(number=2, state="closed", agent="agent-2", updated_at=T0),
            ]
        )
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        for number in (1, 2):
            row, _ = self.store.item(REPO, number, now=T0)
            self.assertEqual(row.agent, "")

    def test_empty_tracker_agent_adopts_nothing(self):
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "")

    def test_a_loop_namespaced_label_is_never_adopted(self):
        fake = FakeTracker([reading(number=1, agent="drive-host-9-0-acme--app-1", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, "")
        self.assertEqual(len(result.conflicts), 1)
        self.assertIn("drive-host-9-0-acme--app-1", result.conflicts[0])

    def test_a_matching_loop_namespaced_claim_reports_no_conflict(self):
        self.stored(1)
        held = self.store.claim(REPO, 1, "drive-host-1-x", "host-1", now=T0 - 50)
        fake = FakeTracker([reading(number=1, agent="drive-host-1-x", updated_at=T0)])
        result = sync.resync_repo(self.store, fake, REPO, operators=["alice"], now=T0)
        self.assertEqual(result.conflicts, ())
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.agent, held.agent)

    def test_the_reserved_namespaces_agree_with_the_loop(self):
        self.assertIn(drive.MANAGED_PREFIX, sync.RESERVED_AGENT_PREFIXES)

    def test_the_pulls_budget_default_agrees_with_the_loop(self):
        self.assertEqual(sync.DEFAULT_PULLS_MAX_CALLS, drive.DEFAULT_PULLS_MAX_CALLS)

    def test_the_audit_default_is_the_registered_setting(self):
        settings._load_providers()
        self.assertEqual(settings.REGISTRY["sync.audit_per_pass"].default, sync.AUDIT_PER_PASS)

    def test_the_audit_limit_resolves_the_host_setting(self):
        self.assertEqual(sync.rolling_audit_limit(), sync.AUDIT_PER_PASS)
        with mock.patch.dict(os.environ, {"KORAPY_SYNC_AUDIT_PER_PASS": "2"}):
            self.assertEqual(sync.rolling_audit_limit(), 2)
        with mock.patch.dict(os.environ, {"KORAPY_SYNC_AUDIT_PER_PASS": "0"}):
            self.assertEqual(sync.rolling_audit_limit(), 0)

    def test_a_broken_audit_setting_is_a_configuration_error(self):
        with mock.patch.dict(os.environ, {"KORAPY_SYNC_AUDIT_PER_PASS": "many"}):
            with self.assertRaises(settings.SettingsError):
                sync.rolling_audit_limit()


class UnreadableListingStore:
    """A store whose repo listing and rows cannot be read."""

    def __init__(self, problem):
        self.problem = problem

    def repos(self):
        raise self.problem

    def items(self, *args, **kwargs):
        raise self.problem

    def claims_all(self):
        raise self.problem

    def drift_flags(self):
        raise self.problem


class SyncAllTest(StoreCase):
    OTHER = "acme/api"

    def corrupt(self, repo, number):
        raw = sqlite3.connect(self.path)
        try:
            raw.execute(
                "UPDATE items SET extra=? WHERE repo=? AND number=?",
                ("{{{broken", repo, number),
            )
            raw.commit()
        finally:
            raw.close()

    def factory(self, feeds):
        table = {repo: FakeTracker(items) for repo, items in feeds.items()}
        return table.__getitem__

    def test_healthy_repos_sync_with_no_lines(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            self.factory(
                {
                    REPO: [reading(number=1, updated_at=T0)],
                    self.OTHER: [reading(repo=self.OTHER, number=2, updated_at=T0)],
                }
            ),
            operators=["alice"],
            now=T0,
        )
        # Each row is applied once by the feed; the rolling audit of
        # the least-recently-verified rows re-reads them without
        # counting, so only feed and board applications drive the exit.
        self.assertEqual(
            (
                seen,
                errors,
                store_errors,
                refused,
                adopt_errors,
                status_errors,
                adopted,
                written,
                audit_errors,
                failed,
            ),
            (2, [], [], [], [], [], (), (), (), ()),
        )
        self.assertEqual(self.store.get_cursor(REPO, sync.CURSOR_NAME), tracker.format_cursor(T0))
        self.assertEqual(
            self.store.get_cursor(self.OTHER, sync.CURSOR_NAME), tracker.format_cursor(T0)
        )

    def test_corrupt_repo_reports_one_line_while_other_repo_syncs(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        self.corrupt(REPO, 1)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            self.factory(
                {
                    REPO: [reading(number=1, updated_at=T0)],
                    self.OTHER: [reading(repo=self.OTHER, number=2, updated_at=T0)],
                }
            ),
            operators=["alice"],
            now=T0,
        )
        # The healthy repo's row is applied once by the feed (the
        # rolling audit re-reads without counting); the corrupt repo's
        # feed already failed, so its audit is skipped and its one
        # store line stands alone.
        self.assertEqual(seen, 1)
        self.assertEqual(errors, [])
        self.assertEqual(refused, [])
        self.assertEqual(adopt_errors, [])
        self.assertEqual(failed, ())
        self.assertEqual(len(store_errors), 1)
        self.assertIn(f"{REPO}#1", store_errors[0])
        self.assertEqual(
            self.store.get_cursor(self.OTHER, sync.CURSOR_NAME), tracker.format_cursor(T0)
        )
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))

    def test_unknown_repo_is_a_tracker_line_not_a_store_line(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(self.store, self.factory({}), operators=["alice"], now=T0)
        self.assertEqual(failed, (REPO,))
        self.assertEqual(seen, 0)
        self.assertEqual(len(errors), 1)
        self.assertIn(REPO, errors[0])
        self.assertEqual(store_errors, [])
        self.assertEqual(refused, [])
        self.assertEqual(adopt_errors, [])

    def test_pr_only_repo_is_skipped_with_no_line(self):
        self.stored(9, repo=self.OTHER, kind="pr", from_fork=True, tracker_updated_at=T0 - 100)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(self.store, self.factory({}), operators=["alice"], now=T0)
        self.assertEqual(failed, ())
        # A repo holding only a pull-request row (a board PR card from a
        # repo with no tracked issues) holds no ticket, so the pass
        # neither spends a feed listing on it nor logs a no-tracker
        # line for it; the row stays for the poll snapshot.
        self.assertEqual(
            (
                seen,
                errors,
                store_errors,
                refused,
                adopt_errors,
                status_errors,
                adopted,
                written,
                audit_errors,
                failed,
            ),
            (0, [], [], [], [], [], (), (), (), ()),
        )
        snapshot = {(row.repo, row.number): row for row in self.store.poll_snapshot()}
        self.assertEqual(snapshot[(self.OTHER, 9)].kind, "pr")

    def test_no_factory_syncs_nothing(self):
        self.assertEqual(
            drive.sync_all(self.store, None, operators=["alice"], now=T0),
            (0, [], [], [], [], [], (), (), (), ()),
        )

    def test_pass_audits_the_rows_the_feed_skipped(self):
        # The offset-paged feed can skip an item for good; the rolling
        # audit re-reads the least-recently-verified rows each pass, so
        # a skipped close still heals without a manual --audit run. The
        # healing re-read does not count as synced.
        self.stored(1, tracker_updated_at=T0 - 100)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker([reading(number=1, state="closed", updated_at=T0)])
        seen, errors, store_errors, refused, _, _, _, _, audit_errors, _ = drive.sync_all(
            self.store,
            lambda repo: fake,
            operators=["alice"],
            now=T0,
        )
        row, _ = self.store.item(REPO, 1, now=T0)
        self.assertEqual(row.state, "closed")
        self.assertEqual(seen, 0)
        self.assertEqual(errors, [])
        self.assertEqual(audit_errors, ())
        self.assertIn(("item", REPO, 1), fake.calls)

    def test_pass_audit_is_bounded(self):
        for number in range(1, 8):
            self.stored(number, tracker_updated_at=T0 - 100)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker(
            [reading(number=number, updated_at=T0) for number in range(1, 8)]
        )
        drive.sync_all(self.store, lambda repo: fake, operators=["alice"], now=T0)
        reread = [call for call in fake.calls if call[0] == "item"]
        self.assertEqual(len(reread), sync.AUDIT_PER_PASS)

    def test_pass_audit_honours_a_custom_cap(self):
        for number in range(1, 8):
            self.stored(number, tracker_updated_at=T0 - 100)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker(
            [reading(number=number, updated_at=T0) for number in range(1, 8)]
        )
        drive.sync_all(self.store, lambda repo: fake, operators=["alice"], now=T0, audit_per_pass=2)
        reread = [call for call in fake.calls if call[0] == "item"]
        self.assertEqual(len(reread), 2)

    def test_pass_audit_can_be_disabled(self):
        self.stored(1, tracker_updated_at=T0 - 100)

        class SkippingFeedTracker(FakeTracker):
            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

        fake = SkippingFeedTracker([reading(number=1, updated_at=T0)])
        seen, errors, store_errors, refused, _, _, _, _, audit_errors, _ = drive.sync_all(
            self.store, lambda repo: fake, operators=["alice"], now=T0, audit_per_pass=0
        )
        self.assertEqual((seen, errors, store_errors, refused, audit_errors), (0, [], [], [], ()))
        self.assertFalse([call for call in fake.calls if call[0] == "item"])

    def test_broken_schema_age_setting_is_a_store_line_not_an_outage(self):
        from tests.test_board_wiring import FakeBoardTracker

        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeBoardTracker(
            [reading(number=1, updated_at=T0)],
            board_items=[reading(number=1, updated_at=T0)],
        )
        with mock.patch.object(
            sync,
            "schema_max_age_limit",
            side_effect=settings.SettingsError("board.schema_max_age_s is broken"),
        ):
            seen, errors, store_errors, refused, _, _, _, _, audit_errors, _ = drive.sync_all(
                self.store, lambda repo: fake, operators=["alice"], now=T0
            )
        # The drive pass has no ops root, so the host setting stays
        # broken for every repo: the board step reports it as a store
        # line (exit 4 with nothing synced), never an outage line, and
        # the schema is never read live.
        self.assertEqual(errors, [])
        self.assertEqual(len(store_errors), 1)
        self.assertIn("board.schema_max_age_s", store_errors[0])
        self.assertEqual(fake.board_calls, [])

    def test_broken_audit_setting_is_a_store_line(self):
        # The ticket's scenario: KORAPY_SYNC_AUDIT_PER_PASS=many. The
        # audit default fails before any repo runs, so the pass reports
        # the line instead of raising past the caller: no repo syncs,
        # nothing is refused, and the audit never runs.
        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        with mock.patch.dict(os.environ, {"KORAPY_SYNC_AUDIT_PER_PASS": "many"}):
            seen, errors, store_errors, refused, _, _, _, _, audit_errors, failed = drive.sync_all(
                self.store, lambda repo: fake, operators=["alice"], now=T0
            )
        self.assertEqual((seen, errors, refused, audit_errors, failed), (0, [], [], (), ()))
        self.assertEqual(len(store_errors), 1)
        self.assertIn("KORAPY_SYNC_AUDIT_PER_PASS", store_errors[0])
        self.assertEqual(fake.calls, [])

    def test_broken_env_audit_default_is_a_store_line(self):
        # One broken env value poisons every settings load, so the
        # audit default itself fails before any repo runs: the pass
        # reports the line instead of raising past the caller.
        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            result = drive.sync_all(self.store, lambda repo: fake, operators=["alice"], now=T0)
        seen, errors, store_errors, refused, _, _, _, _, _, _ = result
        self.assertEqual((seen, errors, refused), (0, [], []))
        self.assertEqual(len(store_errors), 1)
        self.assertIn("KORAPY_BOARD_SCHEMA_MAX_AGE_S", store_errors[0])

    def test_pass_skips_audit_when_the_feed_failed(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        fake.changes_error = "connection refused"
        seen, errors, store_errors, refused, _, _, _, _, audit_errors, failed = drive.sync_all(
            self.store, lambda repo: fake, operators=["alice"], now=T0
        )
        self.assertEqual(seen, 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(failed, (REPO,))
        self.assertEqual(audit_errors, ())
        self.assertFalse([call for call in fake.calls if call[0] == "item"])

    def test_failed_repo_is_reported_while_the_other_repo_syncs(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        down = FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)])
        down.changes_error = "connection refused"
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: down,
        }
        seen, errors, _, _, _, _, _, _, _, failed = drive.sync_all(
            self.store, table.__getitem__, operators=["alice"], now=T0
        )
        self.assertEqual(seen, 1)
        self.assertEqual(len(errors), 1)
        self.assertIn(self.OTHER, errors[0])
        self.assertEqual(failed, (self.OTHER,))

    def test_failed_board_poll_marks_the_repo_failed(self):
        from tests.test_board_wiring import FakeBoardTracker

        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeBoardTracker(
            [reading(number=1, updated_at=T0)],
            board_items=[],
            poll_error=tracker.TrackerError("connection refused"),
        )
        seen, errors, _, _, _, _, _, _, _, failed = drive.sync_all(
            self.store, lambda repo: fake, operators=["alice"], now=T0
        )
        self.assertEqual(len(errors), 1)
        self.assertEqual(failed, (REPO,))

    def test_failing_audit_is_reported_without_failing_the_pass(self):
        # The rolling audit is best-effort: a row the tracker no longer
        # knows (a deleted issue reads as unreachable) is one audit
        # line, never a sync error, so the pass stays green.
        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeTracker()
        fake.item_errors[(REPO, 1)] = tracker.TrackerError("tracker unreachable: gone")
        seen, errors, store_errors, refused, _, _, _, _, audit_errors, failed = drive.sync_all(
            self.store, lambda repo: fake, operators=["alice"], now=T0
        )
        self.assertEqual(failed, ())
        self.assertEqual(seen, 0)
        self.assertEqual(errors, [])
        self.assertEqual(store_errors, [])
        self.assertEqual(refused, [])
        self.assertEqual(len(audit_errors), 1)
        self.assertIn(f"{REPO}#1", audit_errors[0])

    def test_rejected_feed_is_refused_and_unverified(self):
        class RejectingTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        self.stored(1, tracker_updated_at=T0 - 100)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(self.store, lambda repo: RejectingTracker(), operators=["alice"], now=T0)
        self.assertEqual(seen, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(refused), 1)
        self.assertIn("tracker rejected", refused[0])
        self.assertEqual(failed, (REPO,))
        self.assertEqual(store_errors, [])
        self.assertEqual(adopt_errors, [])
        self.assertEqual(audit_errors, ())

    def test_rejected_board_poll_is_refused_and_unverified(self):
        from tests.test_board_wiring import FakeBoardTracker

        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeBoardTracker(
            [reading(number=1, updated_at=T0)],
            board_items=[],
            poll_error=tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)"),
        )
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(self.store, lambda repo: fake, operators=["alice"], now=T0)
        self.assertEqual(errors, [])
        self.assertEqual(len(refused), 1)
        self.assertIn("tracker rejected", refused[0])
        self.assertEqual(failed, (REPO,))

    def test_adopt_refused_after_a_fresh_poll_stays_verified(self):
        from tests.test_board_wiring import FakeBoardTracker

        class AdoptRejectingBoardTracker(FakeBoardTracker):
            board_adopt_limit = 10

            def adopt_missing(self, project_id, repo, present, *, limit, now):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        self.stored(1, tracker_updated_at=T0 - 100)
        fake = AdoptRejectingBoardTracker(
            [reading(number=1, updated_at=T0)],
            board_items=[reading(number=1, updated_at=T0)],
        )
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(self.store, lambda repo: fake, operators=["alice"], now=T0)
        self.assertEqual(errors, [])
        self.assertEqual(len(refused), 1)
        self.assertIn("tracker rejected", refused[0])
        self.assertEqual(failed, ())

    def test_unreadable_repo_listing_is_one_store_line(self):
        for problem in (
            board.StoreError("test listing unreadable"),
            sqlite3.OperationalError("test listing unreadable"),
        ):
            with self.subTest(problem=type(problem).__name__):
                store = UnreadableListingStore(problem)
                self.assertEqual(
                    drive.sync_all(store, self.factory({}), operators=["alice"], now=T0),
                    (
                        0,
                        [],
                        [f"store repo listing unreadable: {problem}"],
                        [],
                        [],
                        [],
                        (),
                        (),
                        (),
                        (),
                    ),
                )

    def test_rejected_board_schema_is_refused_not_an_error(self):
        class RejectingBoardTracker(FakeTracker):
            board_poll_pages = 5

            def changes(self, repo, cursor):
                self.calls.append(("changes", repo, cursor))
                return [], cursor

            def board_schema(self):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

            def poll(self, schema, *, after=None, max_pages=5, stored=None):
                return [], None

        self.stored(1, tracker_updated_at=T0 - 100)
        (
            seen,
            errors,
            store_errors,
            refused,
            adopt_errors,
            status_errors,
            adopted,
            written,
            audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            lambda repo: RejectingBoardTracker([reading(number=1, updated_at=T0)]),
            operators=["alice"],
            now=T0,
        )
        # The rolling audit re-reads the stored row but never counts
        # it, so the refused board step reads as nothing synced.
        self.assertEqual(seen, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(refused), 1)
        self.assertIn("tracker rejected", refused[0])
        self.assertEqual(failed, ())
        self.assertEqual(store_errors, [])
        self.assertEqual(adopt_errors, [])
        self.assertEqual(audit_errors, ())

    def test_spent_rest_budget_skips_every_repo_without_failing(self):
        from korapy import trackers

        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        budget = trackers.RestBudget(1)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app"])
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)]),
        }
        consulted = []

        def factory(repo):
            consulted.append(repo)
            return table[repo]

        self.assertEqual(
            drive.sync_all(self.store, factory, operators=["alice"], now=T0, rest_budget=budget),
            (0, [], [], [], [], [], (), (), (), ("acme/api", "acme/app")),
        )
        self.assertEqual(consulted, [])
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))
        self.assertIsNone(self.store.get_cursor(self.OTHER, sync.CURSOR_NAME))

    def test_partially_spent_budget_marks_the_skipped_repo_failed(self):
        from korapy import trackers

        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        budget = trackers.RestBudget(2)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app/issues"])
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)]),
        }

        def factory(repo):
            if repo == self.OTHER:
                budget.wrap(lambda args: "{}")(["api", "repos/acme/api/issues"])
            return table[repo]

        (
            seen,
            errors,
            _store_errors,
            _refused,
            _adopt_errors,
            _status_errors,
            _adopted,
            _written,
            _audit_errors,
            failed,
        ) = drive.sync_all(self.store, factory, operators=["alice"], now=T0, rest_budget=budget)
        self.assertEqual(errors, [])
        self.assertEqual(seen, 1)
        self.assertEqual(failed, (REPO,))
        self.assertIsNotNone(self.store.get_cursor(self.OTHER, sync.CURSOR_NAME))
        self.assertIsNone(self.store.get_cursor(REPO, sync.CURSOR_NAME))

    def test_spent_budget_records_skipped_repos_separately(self):
        from korapy import trackers

        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        budget = trackers.RestBudget(1)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app"])
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)]),
        }
        budget_skipped: set = set()
        (
            seen,
            errors,
            _store_errors,
            _refused,
            _adopt_errors,
            _status_errors,
            _adopted,
            _written,
            _audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            table.__getitem__,
            operators=["alice"],
            now=T0,
            rest_budget=budget,
            budget_skipped=budget_skipped,
        )
        self.assertEqual((seen, errors), (0, []))
        self.assertEqual(failed, (self.OTHER, REPO))
        self.assertEqual(budget_skipped, {REPO, self.OTHER})

    def test_genuinely_failed_repo_is_not_budget_skipped(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        fake = FakeTracker([reading(number=1, updated_at=T0)])
        fake.changes_error = "connection refused"
        budget_skipped: set = set()
        (
            seen,
            errors,
            _store_errors,
            _refused,
            _adopt_errors,
            _status_errors,
            _adopted,
            _written,
            _audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            lambda repo: fake,
            operators=["alice"],
            now=T0,
            budget_skipped=budget_skipped,
        )
        self.assertEqual(seen, 0)
        self.assertEqual(len(errors), 1)
        self.assertEqual(failed, (REPO,))
        self.assertEqual(budget_skipped, set())

    def test_partially_spent_budget_records_only_the_unrun_repo(self):
        from korapy import trackers

        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        budget = trackers.RestBudget(2)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app/issues"])
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)]),
        }

        def factory(repo):
            if repo == self.OTHER:
                budget.wrap(lambda args: "{}")(["api", "repos/acme/api/issues"])
            return table[repo]

        budget_skipped: set = set()
        (
            seen,
            errors,
            _store_errors,
            _refused,
            _adopt_errors,
            _status_errors,
            _adopted,
            _written,
            _audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            factory,
            operators=["alice"],
            now=T0,
            rest_budget=budget,
            budget_skipped=budget_skipped,
        )
        self.assertEqual(errors, [])
        self.assertEqual(seen, 1)
        self.assertEqual(failed, (REPO,))
        self.assertEqual(budget_skipped, {REPO})

    def test_genuine_failure_and_budget_skip_coexist(self):
        from korapy import trackers

        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, repo=self.OTHER, tracker_updated_at=T0 - 100)
        budget = trackers.RestBudget(1)
        down = FakeTracker([reading(repo=self.OTHER, number=2, updated_at=T0)])
        down.changes_error = "connection refused"
        table = {
            REPO: FakeTracker([reading(number=1, updated_at=T0)]),
            self.OTHER: down,
        }

        def factory(repo):
            if repo == self.OTHER:
                budget.wrap(lambda args: "{}")(["api", "repos/acme/api/issues"])
            return table[repo]

        budget_skipped: set = set()
        (
            seen,
            errors,
            _store_errors,
            _refused,
            _adopt_errors,
            _status_errors,
            _adopted,
            _written,
            _audit_errors,
            failed,
        ) = drive.sync_all(
            self.store,
            factory,
            operators=["alice"],
            now=T0,
            rest_budget=budget,
            budget_skipped=budget_skipped,
        )
        self.assertEqual(seen, 0)
        self.assertEqual(len(errors), 1)
        self.assertIn(self.OTHER, errors[0])
        self.assertEqual(failed, (self.OTHER, REPO))
        self.assertEqual(budget_skipped, {REPO})


class StoreErrorKindTest(StoreCase):
    def test_sync_repo_routes_a_corrupt_row_to_store_errors(self):
        self.stored(1, tracker_updated_at=T0 - 100)
        self.stored(2, tracker_updated_at=T0 - 100)
        raw = sqlite3.connect(self.path)
        try:
            raw.execute(
                "UPDATE items SET extra=? WHERE repo=? AND number=?",
                ("{{{broken", REPO, 1),
            )
            raw.commit()
        finally:
            raw.close()
        fake = FakeTracker([reading(number=1, updated_at=T0), reading(number=2, updated_at=T0)])
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.store_errors), 1)
        self.assertIn(f"{REPO}#1", result.store_errors[0])

    def test_sync_repo_reports_two_corrupt_rows_and_applies_the_third(self):
        # Two corrupt rows in one repo: each is one store-error line
        # naming its row, and the pass still moves on to the healthy row.
        for number in (1, 2, 3):
            self.stored(number, tracker_updated_at=T0 - 100)
        raw = sqlite3.connect(self.path)
        try:
            for number in (1, 2):
                raw.execute(
                    "UPDATE items SET extra=? WHERE repo=? AND number=?",
                    ("{{{broken", REPO, number),
                )
            raw.commit()
        finally:
            raw.close()
        fake = FakeTracker(
            [
                reading(number=1, updated_at=T0),
                reading(number=2, updated_at=T0),
                reading(number=3, updated_at=T0),
            ]
        )
        result = sync.sync_repo(self.store, fake, REPO, operators=["alice"], now=T0, cursor=None)
        self.assertEqual(result.items_seen, 1)
        self.assertEqual(result.errors, ())
        self.assertEqual(len(result.store_errors), 2)
        self.assertIn(f"{REPO}#1", result.store_errors[0])
        self.assertIn(f"{REPO}#2", result.store_errors[1])
        for line in result.store_errors:
            self.assertNotIn("\n", line)
        row, _ = self.store.item(REPO, 3, now=T0)
        self.assertEqual(row.title, "Title")


if __name__ == "__main__":
    unittest.main()
