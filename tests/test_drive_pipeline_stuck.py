"""A stuck ticket is released when its head changes and CI is green (ticket 2235).

A ticket that reaches the fix-round limit is marked stuck with the
head at which the limit fired. A stuck ticket whose pull head changed
and whose CI is green at the new head leaves `stuck` for `sent_back`
with the count reset; a new red head, a pending read, the same head,
or no pull at all keeps it stuck. A ticket stuck on review findings
stays stuck at the same head: only a new head releases it. The
release logs once per head with the head named. Fakes only: plain
data and a temporary board store, no `gh`, no network, no real state
dir.
"""

import io
import os
import tempfile
import unittest
from types import SimpleNamespace

from korapy import board, drive, drivehub, pipeline, registry
from korapy import forge as forgeiface
from korapy.eligibility import LinkedPull
from tests.test_drive import project_named, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_tracker import FakeTracker, reading

REPO = "acme/app"
NUMBER = 7
NOW = 2000.0
OLD = "a" * 40
NEW = "b" * 40


class DeriveHeadGreenTest(unittest.TestCase):
    def test_a_new_green_head_derives_the_release(self):
        event = pipeline.derive_event("stuck", checks_green=True, stuck_head=OLD, observed_head=NEW)
        self.assertEqual(event, "head_green")

    def test_a_new_red_head_derives_nothing(self):
        event = pipeline.derive_event("stuck", checks_red=True, stuck_head=OLD, observed_head=NEW)
        self.assertIsNone(event)

    def test_a_pending_read_derives_nothing(self):
        event = pipeline.derive_event(
            "stuck", checks_pending=True, stuck_head=OLD, observed_head=NEW
        )
        self.assertIsNone(event)

    def test_the_same_green_head_derives_nothing(self):
        event = pipeline.derive_event("stuck", checks_green=True, stuck_head=OLD, observed_head=OLD)
        self.assertIsNone(event)

    def test_a_blocking_record_at_the_same_head_derives_nothing(self):
        event = pipeline.derive_event(
            "stuck",
            record_block=True,
            checks_green=True,
            stuck_head=OLD,
            observed_head=OLD,
        )
        self.assertIsNone(event)

    def test_a_missing_recorded_head_never_releases(self):
        # Legacy rows migrated without a recorded head cannot tell a
        # review-findings stick from a checks stick, so no observed
        # head counts as new until one is recorded.
        event = pipeline.derive_event(
            "stuck", checks_green=True, stuck_head=None, observed_head=NEW
        )
        self.assertIsNone(event)

    def test_no_observed_head_derives_nothing(self):
        event = pipeline.derive_event(
            "stuck", checks_green=True, stuck_head=OLD, observed_head=None
        )
        self.assertIsNone(event)

    def test_a_hand_merge_still_beats_the_release(self):
        event = pipeline.derive_event(
            "stuck",
            merged_closed=True,
            checks_green=True,
            stuck_head=OLD,
            observed_head=NEW,
        )
        self.assertEqual(event, "merged_closed")

    def test_a_clearing_decision_still_beats_the_release(self):
        event = pipeline.derive_event(
            "stuck",
            decision_cleared=True,
            checks_green=True,
            stuck_head=OLD,
            observed_head=NEW,
        )
        self.assertEqual(event, "decision_cleared")

    def test_the_release_moves_back_to_sent_back(self):
        self.assertEqual(pipeline.advance("stuck", "head_green"), ("sent_back", "none"))


class StuckHeadStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-store-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def seed(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        return store

    def test_a_stuck_row_records_the_head(self):
        store = self.seed()
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stuck_head"], OLD)

    def test_a_fresh_row_carries_no_stuck_head(self):
        store = self.seed()
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertIsNone(row["stuck_head"])

    def test_leaving_stuck_clears_the_head(self):
        store = self.seed()
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        store.pipeline_set(REPO, NUMBER, "sent_back", now=120.0, fix_rounds=0)
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertIsNone(row["stuck_head"])


class StuckStepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-step-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def seed_stuck(self, head=OLD, rounds=4):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=rounds, stuck_head=head)
        return store

    def step(self, store, **fields):
        out, err = io.StringIO(), io.StringIO()
        events = []
        params = {"observed_head": NEW, "checks_state": "passing"}
        params.update(fields)
        stage = drivehub.pipeline_stuck_step(
            store, REPO, NUMBER, now=NOW, out=out, err=err, events=events, **params
        )
        return stage, out.getvalue(), err.getvalue(), events

    def test_a_new_green_head_releases_the_ticket(self):
        store = self.seed_stuck()
        stage, out, err, events = self.step(store)
        self.assertEqual(stage, "sent_back")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 0)
        self.assertIsNone(row["stuck_head"])
        self.assertIn(NEW, err)
        self.assertIn(NEW, out)
        releases = [event for event in events if event.get("event") == "unstick"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0].get("head"), NEW)

    def test_the_release_logs_once_per_head(self):
        store = self.seed_stuck()
        self.step(store)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        with self.assertRaises(ValueError):
            self.step(store)
        self.assertEqual(row["fix_rounds"], 0)

    def test_a_new_red_head_stays_stuck(self):
        store = self.seed_stuck()
        stage, _out, err, events = self.step(store, checks_state="failing")
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["fix_rounds"], 4)
        self.assertEqual(row["stuck_head"], OLD)
        self.assertNotIn("unstuck", err)
        self.assertEqual(events, [])

    def test_the_same_green_head_stays_stuck(self):
        store = self.seed_stuck()
        stage, _out, err, events = self.step(store, observed_head=OLD)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(events, [])

    def test_a_stuck_row_without_a_pull_stays_stuck(self):
        store = self.seed_stuck()
        stage, _out, _err, events = self.step(store, observed_head=None)
        self.assertEqual(stage, "stuck")
        self.assertEqual(events, [])

    def test_a_hand_merge_leaves_the_row_for_its_owner(self):
        store = self.seed_stuck()
        stage, out, err, events = self.step(store, merged_closed=True)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], OLD)
        self.assertEqual(events, [])
        self.assertNotIn("unstuck", out)
        self.assertNotIn("unstuck", err)

    def test_a_decision_clearance_leaves_the_row_for_its_owner(self):
        store = self.seed_stuck()
        stage, _out, _err, events = self.step(store, decision_cleared=True)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stuck_head"], OLD)
        self.assertEqual(events, [])

    def test_a_row_without_a_head_adopts_the_observed_head_and_stays_stuck(self):
        store = self.seed_stuck(head=None)
        stage, out, err, events = self.step(store)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["fix_rounds"], 4)
        self.assertEqual(row["stuck_head"], NEW)
        self.assertEqual(events, [])
        self.assertNotIn("unstuck", out + err)

    def test_an_adopted_head_releases_only_on_a_later_new_green_head(self):
        store = self.seed_stuck(head=None)
        self.step(store)
        stage, _out, _err, _events = self.step(store)
        self.assertEqual(stage, "stuck")
        later = "d" * 40
        stage, _out, _err, events = self.step(store, observed_head=later)
        self.assertEqual(stage, "sent_back")
        self.assertEqual(events[0].get("head"), later)

    def test_a_hand_merge_does_not_adopt_a_head(self):
        store = self.seed_stuck(head=None)
        self.step(store, merged_closed=True)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertIsNone(row["stuck_head"])

    def test_an_unknown_checks_state_raises(self):
        store = self.seed_stuck()
        with self.assertRaises(ValueError):
            self.step(store, checks_state="unknown")

    def test_a_non_stuck_row_is_a_caller_bug(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        store.pipeline_set(REPO, NUMBER, "sent_back", now=110.0, fix_rounds=1)
        with self.assertRaises(ValueError):
            self.step(store)


class StuckRowsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-rows-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def test_no_stuck_row_lists_empty(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        self.assertEqual(store.pipeline_stuck_rows(), [])

    def test_stuck_rows_list_in_order(self):
        store = stored(self.db, [(REPO, NUMBER, "open"), (REPO, NUMBER + 1, "open")])
        self.addCleanup(store.close)
        for number in (NUMBER + 1, NUMBER):
            store.claim(REPO, number, "agent-1", "host-1", now=100.0)
            store.pipeline_set(REPO, number, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        self.assertEqual(store.pipeline_stuck_rows(), [(REPO, NUMBER), (REPO, NUMBER + 1)])

    def test_a_corrupt_stuck_head_raises(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        store._conn.execute(
            "UPDATE pipeline SET stuck_head=x'05' WHERE repo=? AND number=?", (REPO, NUMBER)
        )
        with self.assertRaises(board.StoreError):
            store.pipeline_stuck_rows()


def _pulls(number=9, state="open"):
    return (LinkedPull(number=number, state=state),)


def _pr(head=NEW, state="passing"):
    return SimpleNamespace(head_sha=head, checks_state=state)


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-sweep-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def seed_stuck(self, head=OLD, rounds=4):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=rounds, stuck_head=head)
        return store

    def sweep(self, store, pulls, pr_for, max_calls=10):
        out, err = io.StringIO(), io.StringIO()
        events = []
        outcome = drive.stuck_pipeline_sweep(
            store,
            pulls,
            pr_for=pr_for,
            max_calls=max_calls,
            now=NOW,
            out=out,
            err=err,
            events=events,
        )
        return outcome, out.getvalue(), err.getvalue(), events

    def test_a_new_green_head_releases_through_the_sweep(self):
        store = self.seed_stuck()
        outcome, out, err, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(outcome["released"], [(REPO, NUMBER)])
        self.assertEqual(outcome["calls"], 1)
        self.assertFalse(outcome["limited"])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 0)
        self.assertIsNone(row["stuck_head"])
        releases = [event for event in events if event.get("event") == "unstick"]
        self.assertEqual(len(releases), 1)
        self.assertEqual(releases[0].get("head"), NEW)
        self.assertIn(NEW, out)
        self.assertIn(NEW, err)

    def test_two_stuck_rows_with_different_heads_release_independently(self):
        other = 12
        store = stored(self.db, [(REPO, NUMBER, "open"), (REPO, other, "open")])
        self.addCleanup(store.close)
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        store.pipeline_set(REPO, other, "stuck", now=110.0, fix_rounds=4, stuck_head=NEW)
        pulls = {(REPO, NUMBER): _pulls(9), (REPO, other): _pulls(10)}
        outcome, _out, _err, events = self.sweep(
            store, pulls, lambda repo, pr_number: _pr(head=NEW)
        )
        self.assertEqual(outcome["released"], [(REPO, NUMBER)])
        self.assertEqual(outcome["calls"], 2)
        first = store.pipeline_get(REPO, NUMBER)
        second = store.pipeline_get(REPO, other)
        assert first is not None and second is not None
        self.assertEqual(first["stage"], "sent_back")
        self.assertEqual(second["stage"], "stuck")
        self.assertEqual(second["stuck_head"], NEW)
        self.assertEqual(len([e for e in events if e.get("event") == "unstick"]), 1)

    def test_a_second_sweep_releases_nothing(self):
        store = self.seed_stuck()
        first, _, _, _ = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(first["released"], [(REPO, NUMBER)])
        second, _, _, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(second["released"], [])
        self.assertEqual(second["calls"], 0)
        self.assertEqual(events, [])

    def test_a_new_red_head_stays_stuck(self):
        store = self.seed_stuck()
        outcome, _, _, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr(state="failing")
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 1)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], OLD)
        self.assertEqual(events, [])

    def test_the_same_green_head_stays_stuck(self):
        store = self.seed_stuck()
        outcome, _, _, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr(head=OLD)
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(events, [])

    def test_a_pending_read_stays_stuck(self):
        store = self.seed_stuck()
        outcome, _, _, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr(state="pending")
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(events, [])

    def test_a_missing_pull_listing_stays_stuck_quietly(self):
        store = self.seed_stuck()
        outcome, _, err, _ = self.sweep(store, {}, lambda repo, pr_number: _pr())
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 0)
        self.assertEqual(err, "")

    def test_several_open_pulls_stay_stuck(self):
        store = self.seed_stuck()
        pulls = (LinkedPull(number=9, state="open"), LinkedPull(number=10, state="open"))

        def fail(repo, pr_number):
            raise AssertionError("no PR read past one open pull")

        outcome, _, _, _ = self.sweep(store, {(REPO, NUMBER): pulls}, fail)
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 0)

    def test_a_merged_pull_stays_stuck_for_its_owner(self):
        store = self.seed_stuck()

        def fail(repo, pr_number):
            raise AssertionError("no PR read for a merged pull")

        outcome, _, _, events = self.sweep(store, {(REPO, NUMBER): _pulls(state="merged")}, fail)
        self.assertEqual(outcome["released"], [])
        self.assertEqual(events, [])

    def test_an_unreadable_pull_stays_stuck(self):
        store = self.seed_stuck()

        def boom(repo, pr_number):
            raise RuntimeError("forge down")

        outcome, _, err, _ = self.sweep(store, {(REPO, NUMBER): _pulls()}, boom)
        self.assertEqual(outcome["released"], [])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertIn("pull read failed", err)

    def test_an_unreadable_checks_state_stays_stuck(self):
        store = self.seed_stuck()
        outcome, _, err, _ = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr(state="unknown")
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 1)
        self.assertIn("checks unreadable", err)

    def test_a_spent_budget_limits_the_sweep(self):
        store = self.seed_stuck()
        outcome, _, err, _ = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr(), max_calls=0
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 0)
        self.assertTrue(outcome["limited"])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")

    def test_a_corrupt_stuck_head_skips_the_whole_sweep(self):
        store = self.seed_stuck()
        store._conn.execute(
            "UPDATE pipeline SET stuck_head=x'05' WHERE repo=? AND number=?", (REPO, NUMBER)
        )
        outcome, _, err, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 0)
        self.assertIn("stuck release skipped", err)
        self.assertEqual(events, [])

    def test_a_corrupt_row_is_reported_and_skipped(self):
        store = self.seed_stuck()
        store._conn.execute(
            "UPDATE pipeline SET fix_rounds=-1 WHERE repo=? AND number=?", (REPO, NUMBER)
        )
        outcome, _, err, events = self.sweep(
            store, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(outcome["calls"], 1)
        self.assertIn("row unreadable", err)
        self.assertEqual(events, [])

    def test_an_overlapping_release_is_skipped_quietly(self):
        store = self.seed_stuck()

        class StaleStore:
            def __init__(self, inner):
                self._inner = inner

            def pipeline_stuck_rows(self):
                return [(REPO, NUMBER)]

            def __getattr__(self, name):
                return getattr(self._inner, name)

        drivehub.pipeline_stuck_step(
            store, REPO, NUMBER, now=NOW, observed_head=NEW, checks_state="passing"
        )
        stale = StaleStore(store)
        outcome, _, err, events = self.sweep(
            stale, {(REPO, NUMBER): _pulls()}, lambda repo, pr_number: _pr()
        )
        self.assertEqual(outcome["released"], [])
        self.assertEqual(events, [])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")


class ApplySendbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-apply-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")

    def seed(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, NUMBER, "agent-1", "host-1", now=100.0)
        return store

    def outcome(self, stage="stuck", action="flag_stuck", head=NEW, rounds=5):
        return drive.Sendback(
            repo=REPO,
            number=NUMBER,
            stage=stage,
            action=action,
            head=head,
            rounds=rounds,
            limit_fired=True,
            outcome="noop",
            stamps=(),
            message="",
            reason="",
        )

    def test_the_limit_move_records_the_head(self):
        store = self.seed()
        stage = drive.apply_sendback(store, self.outcome(), now=NOW)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["fix_rounds"], 5)
        self.assertEqual(row["stuck_head"], NEW)

    def test_leaving_stuck_clears_the_head(self):
        store = self.seed()
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        stage = drive.apply_sendback(
            store, self.outcome(stage="sent_back", action="none", head=NEW, rounds=0), now=NOW
        )
        self.assertEqual(stage, "sent_back")
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertIsNone(row["stuck_head"])

    def test_a_bad_stage_raises(self):
        store = self.seed()
        with self.assertRaises(board.StoreError):
            drive.apply_sendback(store, self.outcome(stage="nope"), now=NOW)


class StuckSupplementPassTest(unittest.TestCase):
    """A needs-decision stuck row is listed and released by the real pass.

    The gate listing skips needs-decision rows, so without the stuck
    supplement the sweep finds no pulls and stays silent. These tests
    run the full claiming pass with fakes and no hand-injected pull
    map: the listing, the single-PR read and the release all happen
    inside the pass.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-pass-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")

    def seed(self):
        store = stored(self.db, [(REPO, NUMBER, "open")])
        self.addCleanup(store.close)
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4, stuck_head=OLD)
        return store

    def tracker(self):
        fake = FakeTracker(
            [
                reading(
                    repo=REPO,
                    number=NUMBER,
                    updated_at=1900.0,
                    labels=("needs-decision",),
                )
            ]
        )
        fake.index[REPO] = {
            NUMBER: [reading(repo=REPO, number=9, kind="pr", state="open", updated_at=1900.0)]
        }
        return fake

    def forge(self, head=NEW, checks="passing"):
        pr = forgeiface.PullRequest(
            repo=REPO,
            number=9,
            state="open",
            base_ref="master",
            base_sha="c" * 40,
            head_ref="feat/7-x",
            head_sha=head,
            author="a",
            from_fork=False,
            labels=(),
            checks_state=checks,
            merge_sha=None,
            merge_state="clean",
        )
        reads = []

        class FakeForge:
            def pull_request(self, repo, number):
                reads.append((repo, number))
                return pr

            def total_checks(self, repo, sha):
                return 0

        return FakeForge(), reads

    def run_claiming(self, store, fake, forge):
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[project_named("blue", "korapy.policies:basic")],
            fake_tracker=fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            launcher=launcher,
            forge=forge,
            stale_after=10**12,
        )
        return code, out.getvalue(), err.getvalue(), launcher

    def test_a_labeled_stuck_row_is_listed_and_released(self):
        store = self.seed()
        fake = self.tracker()
        forge, reads = self.forge()
        code, _out, err, launcher = self.run_claiming(store, fake, forge)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        listings = [call for call in fake.calls if call[0] == "pulls_index"]
        self.assertTrue(listings)
        self.assertIn((REPO, 9), reads)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 0)
        self.assertIsNone(row["stuck_head"])
        self.assertIn(NEW, err)

    def test_a_labeled_stuck_row_with_a_red_head_stays_stuck(self):
        store = self.seed()
        fake = self.tracker()
        forge, _reads = self.forge(checks="failing")
        code, _out, err, launcher = self.run_claiming(store, fake, forge)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], OLD)
        self.assertNotIn("unstuck", err)

    def test_a_headless_labeled_stuck_row_adopts_the_head_then_releases_on_a_new_one(self):
        store = self.seed()
        store.pipeline_set(REPO, NUMBER, "stuck", now=110.0, fix_rounds=4)
        forge, _reads = self.forge(head=NEW)
        code, _out, err, launcher = self.run_claiming(store, self.tracker(), forge)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], NEW)
        self.assertEqual(row["fix_rounds"], 4)
        self.assertNotIn("unstuck", err)
        again, _reads = self.forge(head=NEW)
        self.run_claiming(store, self.tracker(), again)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        later, _reads = self.forge(head="d" * 40)
        code, _out, err, _launcher = self.run_claiming(store, self.tracker(), later)
        self.assertEqual(code, 0)
        row = store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 0)
        self.assertIn("d" * 40, err)


class SendbackLimitBoundaryPassTest(unittest.TestCase):
    """The claim-based fix path never counts toward the pipeline limit.

    Production fix rounds launch through the `fix` kind, which counts
    nothing: the pipeline counter and its limit move belong to the
    send-back step alone, applied through `apply_sendback`. This test
    pins that boundary at pass level: a blocking review opens a real
    fix round, yet the fix-round count is untouched and no stuck move
    happens, so no second writer can corrupt the count the release
    rule compares against (the fresh claim resets the stage to
    `working` through the claim invariant, keeping the count). Wiring
    the send-back execution into the pass flips this test: the count
    must then increment, and at the limit the row must move to
    `stuck` with the observed head recorded.
    """

    APP = "app"
    NUM = 7
    REVIEWER = "drive-a1b2c3d4-7"
    REVIEWER_UNIT = "blue-agent-app-7-r1"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-2235-boundary-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def reviewed_store(self):
        store = stored(self.db, [(self.APP, self.NUM, "open")])
        self.addCleanup(store.close)
        store.claim(self.APP, self.NUM, self.REVIEWER, "host-1", now=NOW - 10.0)
        store.pipeline_set(self.APP, self.NUM, "sent_back", now=110.0, fix_rounds=2)
        return store

    def run_fix(self, store):
        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        record = {
            "verdict": "approve-with-findings",
            "reviewer": "reviewer-1",
            "author": "author-1",
            "findings": [{"severity": "normal", "text": "t"}],
        }
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [(self.APP, self.NUM, "fix")])],
            policy_dir=self.policies,
            fake_tracker=FakeTracker([reading(repo=self.APP, number=self.NUM, updated_at=1900.0)]),
            launcher=launcher,
            agent_states={self.REVIEWER_UNIT: (registry.FINISHED, NOW - 5.0)},
            agent_tickets={self.REVIEWER_UNIT: (self.APP, self.NUM)},
            finished_for={(self.APP, self.NUM): (self.REVIEWER_UNIT, "reviewer")},
            review_reader=lambda repo, number: record,
            now=NOW,
        )
        return code, out.getvalue(), err.getvalue(), launcher

    def test_a_launched_fix_round_counts_nothing_toward_the_limit(self):
        store = self.reviewed_store()
        code, _out, _err, launcher = self.run_fix(store)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        project, repo, number = launcher.calls[0][:3]
        self.assertEqual((project, repo, number), ("blue", self.APP, self.NUM))
        row = store.pipeline_get(self.APP, self.NUM)
        assert row is not None
        self.assertNotEqual(row["stage"], "stuck")
        self.assertEqual(row["fix_rounds"], 2)
        self.assertIsNone(row["stuck_head"])


if __name__ == "__main__":
    unittest.main()
