"""The pipeline stage model (docs/22, ticket 1): pure transition plus store fields.

The transition table lives in `korapy.pipeline`; the store fields live
in the board store's pipeline table. Tests use plain data and a
temporary store only: no `gh`, no network, no real state dir.
"""

import os
import tempfile
import unittest

from korapy import board, pipeline


class AdvanceTableTest(unittest.TestCase):
    def test_every_table_cell(self):
        cases = [
            ("working", "worker_finished", "in_review", "request_review"),
            ("working", "merged_closed", "done", "release"),
            ("in_review", "record_block", "sent_back", "request_fix_round"),
            ("in_review", "record_approve", "verdict_ready", "none"),
            ("in_review", "merged_closed", "done", "release"),
            ("sent_back", "worker_finished", "in_review", "request_review"),
            ("sent_back", "record_block", "sent_back", "request_fix_round"),
            ("sent_back", "record_approve", "verdict_ready", "none"),
            ("sent_back", "merged_closed", "done", "release"),
            ("sent_back", "limit_fired", "stuck", "flag_stuck"),
            ("sent_back", "budget_spent", "stuck", "flag_stuck"),
            ("verdict_ready", "record_block", "sent_back", "request_fix_round"),
            ("verdict_ready", "checks_red", "sent_back", "request_fix_round"),
            ("verdict_ready", "checks_green", "merging", "request_merge"),
            ("verdict_ready", "merged_closed", "done", "release"),
            ("merging", "checks_red", "verdict_ready", "none"),
            ("merging", "checks_green", "merging", "request_merge"),
            ("merging", "merged_closed", "done", "release"),
            ("merging", "merge_refused", "stuck", "flag_stuck"),
            ("stuck", "merged_closed", "done", "release"),
            ("stuck", "decision_cleared", "sent_back", "request_fix_round"),
            ("needs_design", "worker_finished", "needs_design", "none"),
            ("needs_design", "merged_closed", "done", "release"),
            ("needs_design", "decision_cleared", "working", "none"),
            ("needs_design", "design_due", "needs_design", "request_design"),
        ]
        for stage, event, want_stage, want_action in cases:
            with self.subTest(stage=stage, event=event):
                self.assertEqual(pipeline.advance(stage, event), (want_stage, want_action))

    def test_impossible_event_raises(self):
        with self.assertRaises(ValueError):
            pipeline.advance("working", "record_block")
        with self.assertRaises(ValueError):
            pipeline.advance("in_review", "worker_finished")
        with self.assertRaises(ValueError):
            pipeline.advance("verdict_ready", "worker_finished")
        with self.assertRaises(ValueError):
            pipeline.advance("merging", "record_block")
        with self.assertRaises(ValueError):
            pipeline.advance("stuck", "worker_finished")
        with self.assertRaises(ValueError):
            pipeline.advance("needs_design", "record_block")

    def test_unknown_stage_and_event_raise(self):
        with self.assertRaises(ValueError):
            pipeline.advance("queued", "worker_finished")
        with self.assertRaises(ValueError):
            pipeline.advance("working", "no_such_event")


class DeriveEventTest(unittest.TestCase):
    def test_unknown_stage_raises(self):
        with self.assertRaises(ValueError):
            pipeline.derive_event("queued", worker_finished=True)

    def test_pending_checks_derive_nothing(self):
        event = pipeline.derive_event(
            "verdict_ready", checks_pending=True, checks_red=False, checks_green=False
        )
        self.assertIsNone(event)
        event = pipeline.derive_event(
            "merging", checks_pending=True, checks_red=False, checks_green=False
        )
        self.assertIsNone(event)

    def test_pending_waits_only_where_checks_have_a_cell(self):
        # verdict_ready and merging wait on a pending checks read.
        self.assertIsNone(pipeline.derive_event("verdict_ready", checks_pending=True))
        self.assertIsNone(pipeline.derive_event("merging", checks_pending=True))
        # Elsewhere the pending read falls through to the row's own event.
        event = pipeline.derive_event("sent_back", checks_pending=True, worker_finished=True)
        self.assertEqual(event, "worker_finished")
        event = pipeline.derive_event("working", checks_pending=True, worker_finished=True)
        self.assertEqual(event, "worker_finished")
        event = pipeline.derive_event("needs_design", checks_pending=True, design_due=True)
        self.assertEqual(event, "design_due")
        # And a pending read alone derives nothing anywhere.
        self.assertIsNone(pipeline.derive_event("sent_back", checks_pending=True))
        self.assertIsNone(pipeline.derive_event("working", checks_pending=True))

    def test_merge_refused_derives_only_in_merging(self):
        event = pipeline.derive_event("merging", merge_refused=True)
        self.assertEqual(event, "merge_refused")
        # No other stage has the merge_refused cell.
        self.assertIsNone(pipeline.derive_event("working", merge_refused=True))
        self.assertIsNone(pipeline.derive_event("sent_back", merge_refused=True))
        self.assertIsNone(pipeline.derive_event("verdict_ready", merge_refused=True))
        # A hand merge still beats a refusal report.
        event = pipeline.derive_event("merging", merged_closed=True, merge_refused=True)
        self.assertEqual(event, "merged_closed")
        # The checks state still beats the execution report.
        event = pipeline.derive_event("merging", checks_red=True, merge_refused=True)
        self.assertEqual(event, "checks_red")

    def test_derivation_precedence_order(self):
        # merged/closed beats everything, even hold.
        event = pipeline.derive_event("in_review", merged_closed=True, held=True, record_block=True)
        self.assertEqual(event, "merged_closed")
        # decision cleared beats the record grade.
        event = pipeline.derive_event("stuck", decision_cleared=True, record_block=True)
        self.assertEqual(event, "decision_cleared")
        # record block beats checks green.
        event = pipeline.derive_event("verdict_ready", record_block=True, checks_green=True)
        self.assertEqual(event, "record_block")
        # checks beat worker finished where both could apply; worker
        # finished has no cell in verdict_ready so checks win by scoping.
        event = pipeline.derive_event(
            "verdict_ready",
            checks_green=True,
            worker_finished=True,
        )
        self.assertEqual(event, "checks_green")
        # worker finished beats the limit.
        event = pipeline.derive_event("sent_back", worker_finished=True, limit_fired=True)
        self.assertEqual(event, "worker_finished")

    def test_hold_keeps_stage(self):
        event = pipeline.derive_event("working", held=True, worker_finished=True)
        self.assertIsNone(event)
        event = pipeline.derive_event("sent_back", held=True, record_block=True)
        self.assertIsNone(event)
        # Hold still releases on a hand merge.
        event = pipeline.derive_event("working", held=True, merged_closed=True)
        self.assertEqual(event, "merged_closed")

    def test_scoping_ignores_events_without_a_cell(self):
        # decision_cleared has no cell in working: it derives nothing.
        self.assertIsNone(pipeline.derive_event("working", decision_cleared=True))
        # design_due only fires from needs_design.
        self.assertIsNone(pipeline.derive_event("working", design_due=True))
        self.assertEqual(pipeline.derive_event("needs_design", design_due=True), "design_due")
        # limit only fires from sent_back.
        self.assertIsNone(pipeline.derive_event("working", limit_fired=True))
        self.assertEqual(pipeline.derive_event("sent_back", limit_fired=True), "limit_fired")


class PipelineStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.store = board.open_store(self.db)

    def tearDown(self):
        try:
            self.store.close()
        finally:
            self.tmp.cleanup()

    def _seed_issue(self, repo="app", number=7):
        self.store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                kind="issue",
                title="t",
                body="b",
                state="open",
                author="op",
                labels=[],
                priority="",
                assignees=[],
                url="",
                tracker_updated_at=1.0,
                extra={},
            ),
            operators=["op"],
            now=1.0,
        )

    def test_unclaimed_carries_no_stage(self):
        self._seed_issue()
        self.assertIsNone(self.store.pipeline_get("app", 7))

    def test_claiming_sets_working(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        self.assertEqual(row["stage"], "working")
        self.assertEqual(row["updated_at"], 100.0)
        self.assertEqual(row["fix_rounds"], 0)

    def test_claim_with_bad_now_raises_store_error(self):
        self._seed_issue()
        with self.assertRaises(board.StoreError):
            self.store.claim("app", 7, "agent-1", "host-1", now="not-a-time")

    def test_reclaim_moves_to_working_and_keeps_fix_rounds(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store.pipeline_set("app", 7, "sent_back", now=110.0, fix_rounds=2)
        self.store.release("app", 7, "agent-1", 1, now=120.0)
        self.store.claim("app", 7, "agent-2", "host-1", now=130.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        self.assertEqual(row["stage"], "working")
        self.assertEqual(row["updated_at"], 130.0)
        self.assertEqual(row["fix_rounds"], 2)

    def test_same_holder_reclaim_fills_a_missing_row(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store._conn.execute("DELETE FROM pipeline WHERE repo=? AND number=?", ("app", 7))
        self.assertIsNone(self.store.pipeline_get("app", 7))
        self.store.claim("app", 7, "agent-1", "host-1", now=110.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "working")

    def test_same_holder_reclaim_keeps_an_existing_stage(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store.pipeline_set("app", 7, "sent_back", now=110.0, fix_rounds=2)
        self.store.claim("app", 7, "agent-1", "host-1", now=120.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 2)

    def test_same_holder_epoch_adoption_fills_a_missing_row(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store._conn.execute("DELETE FROM pipeline WHERE repo=? AND number=?", ("app", 7))
        self.assertIsNone(self.store.pipeline_get("app", 7))
        self.store.claim("app", 7, "agent-1", "host-1", now=110.0, epoch=2)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "working")

    def test_same_holder_epoch_adoption_keeps_an_existing_stage(self):
        self._seed_issue()
        self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store.pipeline_set("app", 7, "sent_back", now=110.0, fix_rounds=2)
        self.store.claim("app", 7, "agent-1", "host-1", now=120.0, epoch=2)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 2)

    def test_refresh_claim_heals_a_missing_row(self):
        self._seed_issue()
        claim = self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store._conn.execute("DELETE FROM pipeline WHERE repo=? AND number=?", ("app", 7))
        self.assertIsNone(self.store.pipeline_get("app", 7))
        self.store.refresh_claim("app", 7, "agent-1", claim.epoch, now=110.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "working")

    def test_refresh_claim_keeps_an_existing_stage(self):
        self._seed_issue()
        claim = self.store.claim("app", 7, "agent-1", "host-1", now=100.0)
        self.store.pipeline_set("app", 7, "sent_back", now=110.0, fix_rounds=2)
        self.store.refresh_claim("app", 7, "agent-1", claim.epoch, now=120.0)
        row = self.store.pipeline_get("app", 7)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 2)

    def test_pipeline_get_rejects_a_corrupt_stage(self):
        self._seed_issue()
        self.store._conn.execute(
            "INSERT INTO pipeline(repo, number, stage, updated_at, fix_rounds)"
            " VALUES(?, ?, ?, ?, ?)",
            ("app", 7, "queued", 100.0, 0),
        )
        with self.assertRaises(board.StoreError):
            self.store.pipeline_get("app", 7)

    def test_pipeline_get_rejects_a_bad_updated_at(self):
        self._seed_issue()
        self.store._conn.execute(
            "INSERT INTO pipeline(repo, number, stage, updated_at, fix_rounds)"
            " VALUES(?, ?, ?, ?, ?)",
            ("app", 7, "working", "not-a-time", 0),
        )
        with self.assertRaises(board.StoreError):
            self.store.pipeline_get("app", 7)

    def test_pipeline_get_rejects_bad_fix_rounds(self):
        for bad in (-1, "two", 1.5):
            with self.subTest(fix_rounds=bad):
                self._seed_issue()
                self.store._conn.execute(
                    "INSERT INTO pipeline(repo, number, stage, updated_at, fix_rounds)"
                    " VALUES(?, ?, ?, ?, ?)",
                    ("app", 7, "working", 100.0, bad),
                )
                with self.assertRaises(board.StoreError):
                    self.store.pipeline_get("app", 7)
                self.store._conn.execute(
                    "DELETE FROM pipeline WHERE repo=? AND number=?", ("app", 7)
                )

    def test_pipeline_set_rejects_bad_input(self):
        self._seed_issue()
        with self.assertRaises(board.StoreError):
            self.store.pipeline_set("app", 7, "queued", now=100.0)
        with self.assertRaises(board.StoreError):
            self.store.pipeline_set("app", 7, "working", now=100.0, fix_rounds=-1)
        with self.assertRaises(board.StoreError):
            self.store.pipeline_set("app", 7, "working", now=100.0, fix_rounds=True)
        with self.assertRaises(board.StoreError):
            self.store.pipeline_set("app", 7, "working", now="not-a-time")


if __name__ == "__main__":
    unittest.main()
