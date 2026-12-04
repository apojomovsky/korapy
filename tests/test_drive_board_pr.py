"""Board rows with an open pull request: review or refusal, never a fresh start.

A board-mode project gates work on the board Status column, so its
policy lets `In Review` (and `Claimed`) cards through. When the worker
behind such a card finished with its pull request still open, the pass
must hand the ticket to a reviewer (a held claim becomes a reviewer
takeover) or leave it alone (an unclaimed ticket is refused as not a
fresh start): it must never plan or launch a fresh worker on finished
work.

The claiming pass lists linked pulls and already refuses or takes
over through them. `--plan` never contacts the tracker, so its rows
carry no pulls; its only open-pull evidence is the Status verdict the
sync recorded on the row (`status_sets`, derived `review`). These
tests pin both halves through the real pass with fake transports: a
temporary board store, the ready-made basic policy, an in-memory
tracker double for the pulls listing, and a recording launcher.
"""

import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from korapy import board, boardstatus, drive, eligibility
from tests.test_drive import project_named
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_tracker import FakeTracker, reading

NOW = 2000.0
REPO = "acme/app"
WORKER = "drive-testworker-7"


def board_stored(path, rows):
    """A board store holding rows with board Status extras and records.

    `rows` are `(repo, number, state, board_status)`; a non-empty
    board status is stored both as the row's `board_status` extra (what
    the board poll carries) and as the recorded Status verdict (what
    the sync derives from its pulls listing), so plan rows read it
    with no tracker contact.
    """
    store = board.open_store(path)
    for repo, number, state, status in rows:
        store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                kind="issue",
                title=f"Title {number}",
                body="Body",
                state=state,
                author="operator",
                labels=[],
                priority="",
                assignees=[],
                url=f"https://example.com/{repo}/{number}",
                tracker_updated_at=1000.0,
                extra={"board_status": status} if status else {},
            ),
            operators=["operator"],
            now=1000.0,
        )
        if status == "In Review":
            store.record_status_set(
                repo, number, "option-in-review", boardstatus.REVIEW, now=1000.0
            )
    return store


def open_pr_tracker(number=7, pr=9):
    """A tracker double with one open issue and one open pull on it."""
    fake = FakeTracker([reading(repo=REPO, number=number, updated_at=1900.0)])
    fake.index[REPO] = {number: [reading(repo=REPO, number=pr, kind="pr", state="open")]}
    return fake


def merged_pr_tracker(number=7, pr=9):
    """A tracker double with one open issue and one merged pull on it."""
    fake = FakeTracker([reading(repo=REPO, number=number, updated_at=1900.0)])
    fake.index[REPO] = {
        number: [reading(repo=REPO, number=pr, kind="pr", state="merged", merged_at=1950.0)]
    }
    return fake


class BoardOpenPrTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-board-pr-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")

    def run_claiming(self, store, fake, launcher, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": False,
            "found": [project_named("blue", "korapy.policies:basic")],
            "fake_tracker": fake,
            "index_for": drive.pulls_index_for(lambda repo: fake),
            "launcher": launcher,
            "stale_after": 10**12,
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), err.getvalue()

    def run_plan(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": True,
            "found": [project_named("blue", "korapy.policies:basic")],
            "launcher": FakeLauncher(),
            "stale_after": 10**12,
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), err.getvalue()

    def test_plan_held_finished_worker_with_open_pr_gets_a_review_row(self):
        store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
        self.addCleanup(store.close)
        store.claim(REPO, 7, WORKER, "host-1", now=NOW - 10.0)
        code, out, _ = self.run_plan(store, finished_for={(REPO, 7): (WORKER, "worker", "ok")})
        self.assertEqual(code, 0)
        self.assertIn("reviewer takes over", out)
        self.assertNotIn("fresh start", out)
        self.assertIn("pulls calls 0", out)

    def test_plan_unclaimed_open_pr_is_refused_never_a_fresh_start(self):
        store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
        self.addCleanup(store.close)
        code, out, _ = self.run_plan(store, finished_for={(REPO, 7): (WORKER, "worker", "ok")})
        self.assertEqual(code, 0)
        self.assertIn("not a fresh start", out)
        self.assertNotIn("unclaimed, fresh start", out)

    def test_claiming_held_finished_worker_with_open_pr_gets_a_review_row(self):
        store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
        self.addCleanup(store.close)
        store.claim(REPO, 7, WORKER, "host-1", now=NOW - 10.0)
        launcher = FakeLauncher()
        fake = open_pr_tracker()
        code, out, _ = self.run_claiming(
            store,
            fake,
            launcher,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        project, repo, number, kind, _agent, _title, author = launcher.calls[0]
        self.assertEqual((project, repo, number, kind, author), ("blue", REPO, 7, "review", WORKER))
        self.assertIn("reviewer takes over", out)
        self.assertNotIn("fresh start", out)
        self.assertIn("pulls calls 1", out)
        pulls_calls = [call for call in fake.calls if call[0] == "pulls_index"]
        self.assertEqual(len(pulls_calls), 1)

    def test_claiming_unclaimed_open_pr_is_refused_never_a_fresh_start(self):
        store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        code, out, _ = self.run_claiming(
            store,
            open_pr_tracker(),
            launcher,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("not a fresh start", out)
        self.assertNotIn("unclaimed, fresh start", out)

    def test_claiming_stale_review_record_with_no_live_pulls_is_refused(self):
        store = board_stored(self.db, [(REPO, 7, "open", "Available")])
        self.addCleanup(store.close)
        store.record_status_set(REPO, 7, "option-in-review", boardstatus.REVIEW, now=1000.0)
        fake = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
        launcher = FakeLauncher()
        code, out, _ = self.run_claiming(store, fake, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("board shows in review at last sync, not a fresh start", out)
        self.assertNotIn("unclaimed, fresh start", out)

    def test_claiming_merged_pr_withdraws_an_open_board_ticket(self):
        store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        code, out, _ = self.run_claiming(
            store,
            merged_pr_tracker(),
            launcher,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertNotIn("fresh start", out)
        self.assertNotIn("reviewer takes over", out)

    def test_board_row_without_pr_or_record_still_starts(self):
        for plan in (False, True):
            with self.subTest(plan=plan):
                path = os.path.join(self.tmp.name, f"board-{plan}.sqlite")
                store = board_stored(path, [(REPO, 7, "open", "Available")])
                self.addCleanup(store.close)
                if plan:
                    code, out, _ = self.run_plan(store)
                else:
                    fake = FakeTracker([reading(repo=REPO, number=7, updated_at=1900.0)])
                    launcher = FakeLauncher()
                    code, out, _ = self.run_claiming(store, fake, launcher)
                    self.assertEqual(len(launcher.calls), 1)
                    self.assertEqual(launcher.calls[0][3], "start")
                self.assertEqual(code, 0)
                self.assertIn("unclaimed, fresh start", out)

    def test_plan_with_unreadable_status_records_is_exit_four(self):
        errors = (
            board.StoreError("status_sets gone"),
            sqlite3.OperationalError("no such table: status_sets"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
                self.addCleanup(store.close)
                launcher = FakeLauncher()
                with mock.patch.object(store, "status_set_of", side_effect=error):
                    code, out, err = self.run_plan(store, launcher=launcher)
                self.assertEqual(code, drive.USAGE)
                self.assertEqual(launcher.calls, [])
                self.assertIn(f"korapy drive: cannot read Status records: {error}", err)

    def test_claiming_with_unreadable_status_records_is_exit_four(self):
        errors = (
            board.StoreError("status_sets gone"),
            sqlite3.OperationalError("no such table: status_sets"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                store = board_stored(self.db, [(REPO, 7, "open", "In Review")])
                self.addCleanup(store.close)
                launcher = FakeLauncher()
                with mock.patch.object(store, "status_set_of", side_effect=error):
                    code, out, err = self.run_claiming(store, open_pr_tracker(), launcher)
                self.assertEqual(code, drive.USAGE)
                self.assertEqual(launcher.calls, [])
                self.assertIn(f"korapy drive: cannot read Status records: {error}", err)


class BoardReviewRecordTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-board-review-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def test_recorded_review_rides_the_row(self):
        item = board.Item(repo=REPO, number=7, extra={"board_status": "In Review"})
        (row,) = eligibility.rows_from_items([item], review_by_key={(REPO, 7): True})
        self.assertTrue(row.board_review)

    def test_other_records_and_missing_rows_read_as_no_review(self):
        item = board.Item(repo=REPO, number=7, extra={"board_status": "Available"})
        (row,) = eligibility.rows_from_items([item], review_by_key={(REPO, 7): False})
        self.assertFalse(row.board_review)
        (bare,) = eligibility.rows_from_items([item])
        self.assertFalse(bare.board_review)

    def test_recorded_review_map_reads_only_review_verdicts(self):
        store = board_stored(
            self.db,
            [
                (REPO, 7, "open", "In Review"),
                (REPO, 8, "open", "Available"),
            ],
        )
        self.addCleanup(store.close)
        store.record_status_set(REPO, 8, "option-available", boardstatus.AVAILABLE, now=1000.0)
        found = drive.board_review_keys(store, store.items())
        self.assertEqual(found, {(REPO, 7): True, (REPO, 8): False})


if __name__ == "__main__":
    unittest.main()
