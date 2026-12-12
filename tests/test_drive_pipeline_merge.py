"""The loop's pipeline merge step (docs/22, ticket 5): merging rows merge.

A row in `merging` with green checks merges the approved head through
the same serialized `merge.run_merge` path as `korapy merge` (per-repo
lock, head pinned), then moves to `done` and releases the claim. A
lost lock race and pending checks keep the stage for the next pass; a
refused merge (a moved head, a failed precondition) moves to `stuck`
with the cause journaled and the `needs-decision` label applied. Fakes
only: a temporary board store, an in-memory forge, review records on
disk under a temporary sessions root. No `gh`, no network, no real
state dir.
"""

import fcntl
import io
import os
import tempfile
import unittest
from unittest import mock

from korapy import board, drivehub, merge, reviewrecord
from korapy import tracker as iface
from tests.test_drive import stored
from tests.test_forge import MERGE_SHA, FakeForge, make_pr
from tests.test_reviewrecord import prove_reviewer
from tests.test_tracker import FakeTracker

NOW = 2000.0
HOST = "host-1"
REPO = "acme/app"
SHORT = "app"
NUMBER = 7
PR = 9
BASE = "a" * 40
HEAD = "b" * 40
OTHER = "c" * 40


def record_head(root, head=HEAD, verdict="approve"):
    leaf = prove_reviewer(SHORT, NUMBER, "reviewer-1", root)
    reviewrecord.write_record(
        SHORT,
        NUMBER,
        head,
        reviewer="reviewer-1",
        author="worker-1",
        verdict=verdict,
        findings=[],
        session=leaf,
        sessions_root=root,
    )


class PipelineMergeStepTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-pipeline-merge-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.sessions = os.path.join(self.tmp, "sessions")
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp, "state")
        os.environ["KORAPY_SESSIONS"] = self.sessions
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp, "config")
        self.db = os.path.join(self.tmp, "board.sqlite")
        record_head(self.sessions)

    def seed_merging(self, store=None):
        store = store or stored(self.db, [(REPO, NUMBER, "open")])
        claim = store.claim(REPO, NUMBER, "worker-1", HOST, now=1000.0)
        store.pipeline_set(REPO, NUMBER, "merging", now=1500.0)
        return store, claim

    def fake(self, head=HEAD, checks_state="passing", body="Closes #7", files=None):
        if files is None:
            files = ("tests/test_x.py",)
        return FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=PR,
                    base_sha=BASE,
                    head_sha=head,
                    body=body,
                    checks_state=checks_state,
                )
            ],
            files={(REPO, PR): files},
        )

    def step(self, store, claim, fake, tracker, **fields):
        out, err = io.StringIO(), io.StringIO()
        events = []
        params = {
            "checks_state": "passing",
            "merged_closed": False,
            "cwd": self.tmp,
        }
        params.update(fields)
        stage = drivehub.pipeline_merge_step(
            store,
            REPO,
            NUMBER,
            now=NOW,
            head_sha=HEAD,
            forge_repo=REPO,
            pr_number=PR,
            ticket_repo=SHORT,
            claim=claim,
            forge=fake,
            tracker=tracker,
            out=out,
            err=err,
            events=events,
            **params,
        )
        return stage, out.getvalue(), err.getvalue(), events

    def hold_lock(self):
        """Hold the per-repo merge lock the way another merger would."""
        path = merge.lock_path(REPO)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd

    def test_green_merge_releases_and_moves_to_done(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()
        tracker = FakeTracker()
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "done")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "done")
        self.assertIsNone(store.claim_of(REPO, NUMBER))
        self.assertEqual(fake.calls, [("merge", REPO, PR, HEAD, "squash")])
        self.assertEqual(fake.pull_request(REPO, PR).merge_sha, MERGE_SHA)
        self.assertIn("merged", err)
        self.assertEqual(events, [])
        self.assertEqual(tracker.calls, [])

    def test_lock_race_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()
        self.hold_lock()
        tracker = FakeTracker()
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(fake.calls, [])
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])
        self.assertIn("stage kept", err)

    def test_pending_checks_derive_no_event_and_keep_stage(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(checks_state="pending")
        tracker = FakeTracker()
        stage, _, _, events = self.step(store, claim, fake, tracker, checks_state="pending")
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.requested, [])
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])

    def test_moved_head_refuses_into_stuck_with_cause_journaled(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(head=OTHER)
        tracker = FakeTracker()
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertIn((REPO, NUMBER), [(c[1], c[2]) for c in tracker.calls if c[0] == "add_label"])
        labels = [c[3] for c in tracker.calls if c[0] == "add_label"]
        self.assertIn(iface.NEEDS_DECISION, labels)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "merge_refused")
        self.assertEqual(events[0]["ticket"], f"{REPO}#{NUMBER}")
        self.assertIn("head", events[0]["cause"])
        self.assertIn("no longer the tip", events[0]["cause"])
        self.assertIn("stuck", err)

    def test_failed_precondition_refuses_into_stuck(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(files=())
        tracker = FakeTracker()
        stage, _, _, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "stuck")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        labels = [c[3] for c in tracker.calls if c[0] == "add_label"]
        self.assertIn(iface.NEEDS_DECISION, labels)
        self.assertEqual(len(events), 1)
        self.assertIn("tests", events[0]["cause"])

    def test_checks_red_returns_to_verdict_ready_without_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(checks_state="failing")
        tracker = FakeTracker()
        stage, _, _, events = self.step(store, claim, fake, tracker, checks_state="failing")
        self.assertEqual(stage, "verdict_ready")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "verdict_ready")
        self.assertEqual(fake.calls, [])
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])

    def test_late_checks_failure_returns_to_verdict_ready(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(checks_state="failing")
        tracker = FakeTracker()
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "verdict_ready")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("verdict_ready", NOW))
        self.assertEqual(fake.calls, [])
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])
        self.assertIn("verdict_ready", err)

    def test_late_checks_pending_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(checks_state="pending")
        tracker = FakeTracker()
        stage, _, _, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(fake.calls, [])
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])

    def test_hand_merged_ticket_moves_to_done_and_releases(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()
        tracker = FakeTracker()
        stage, _, _, events = self.step(store, claim, fake, tracker, merged_closed=True)
        self.assertEqual(stage, "done")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "done")
        self.assertIsNone(store.claim_of(REPO, NUMBER))
        self.assertEqual(fake.calls, [])
        self.assertEqual(fake.requested, [])
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])

    def test_forge_is_a_required_seam(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        with self.assertRaises(TypeError):
            drivehub.pipeline_merge_step(
                store,
                REPO,
                NUMBER,
                now=NOW,
                head_sha=HEAD,
                forge_repo=REPO,
                pr_number=PR,
                ticket_repo=SHORT,
                claim=claim,
                forge=None,
                tracker=FakeTracker(),
                checks_state="passing",
                merged_closed=False,
            )

    def test_non_merging_stage_raises(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        store.pipeline_set(REPO, NUMBER, "verdict_ready", now=1500.0)
        with self.assertRaises(ValueError):
            drivehub.pipeline_merge_step(
                store,
                REPO,
                NUMBER,
                now=NOW,
                head_sha=HEAD,
                forge_repo=REPO,
                pr_number=PR,
                ticket_repo=SHORT,
                claim=claim,
                forge=self.fake(),
                tracker=FakeTracker(),
                checks_state="passing",
                merged_closed=False,
            )

    def test_claim_is_a_required_seam(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        with self.assertRaises(TypeError):
            drivehub.pipeline_merge_step(
                store,
                REPO,
                NUMBER,
                now=NOW,
                head_sha=HEAD,
                forge_repo=REPO,
                pr_number=PR,
                ticket_repo=SHORT,
                claim=None,
                forge=self.fake(),
                tracker=FakeTracker(),
                checks_state="passing",
                merged_closed=False,
            )

    def test_reads_have_no_defaults(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        params = {
            "now": NOW,
            "head_sha": HEAD,
            "forge_repo": REPO,
            "pr_number": PR,
            "ticket_repo": SHORT,
            "claim": claim,
            "forge": self.fake(),
            "tracker": FakeTracker(),
        }
        with self.assertRaises(TypeError):
            drivehub.pipeline_merge_step(store, REPO, NUMBER, **params)

    def test_unknown_checks_state_raises(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        with self.assertRaises(ValueError):
            drivehub.pipeline_merge_step(
                store,
                REPO,
                NUMBER,
                now=NOW,
                head_sha=HEAD,
                forge_repo=REPO,
                pr_number=PR,
                ticket_repo=SHORT,
                claim=claim,
                forge=self.fake(),
                tracker=FakeTracker(),
                checks_state="unknown",
                merged_closed=False,
            )

    def test_tracker_none_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(head=OTHER)
        out, err = io.StringIO(), io.StringIO()
        events = []
        stage = drivehub.pipeline_merge_step(
            store,
            REPO,
            NUMBER,
            now=NOW,
            head_sha=HEAD,
            forge_repo=REPO,
            pr_number=PR,
            ticket_repo=SHORT,
            claim=claim,
            forge=fake,
            tracker=None,
            out=out,
            err=err,
            events=events,
            checks_state="passing",
            merged_closed=False,
            cwd=self.tmp,
        )
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(events, [])
        self.assertIn("no tracker", err.getvalue())

    def test_tracker_error_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake(head=OTHER)
        tracker = FakeTracker()
        tracker.label_errors[(REPO, NUMBER)] = iface.TrackerError("offline")
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(events, [])
        self.assertIn("needs-decision write failed", err)

    def test_merge_error_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()
        tracker = FakeTracker()
        out, err = io.StringIO(), io.StringIO()
        events = []
        stage = drivehub.pipeline_merge_step(
            store,
            REPO,
            NUMBER,
            now=NOW,
            head_sha="x",
            forge_repo=REPO,
            pr_number=PR,
            ticket_repo=SHORT,
            claim=claim,
            forge=fake,
            tracker=tracker,
            out=out,
            err=err,
            events=events,
            checks_state="passing",
            merged_closed=False,
            cwd=self.tmp,
        )
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(fake.calls, [])
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])
        self.assertIn("stage kept", err.getvalue())

    def test_forge_error_keeps_merging(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()
        fake.fail.add("merge")
        tracker = FakeTracker()
        stage, _, err, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "merging")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["updated_at"]), ("merging", 1500.0))
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-1")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])
        self.assertIn("forge unreachable", err)

    def test_release_race_leaves_done_in_place(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        store.release(REPO, NUMBER, claim.agent, claim.epoch, now=1600.0)
        store.claim(REPO, NUMBER, "worker-2", HOST, now=1700.0)
        store.pipeline_set(REPO, NUMBER, "merging", now=1750.0)
        fake = self.fake()
        tracker = FakeTracker()
        stage, out, _, events = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "done")
        row = store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "done")
        self.assertEqual(store.claim_of(REPO, NUMBER).agent, "worker-2")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(events, [])
        self.assertIn("left held", out)


if __name__ == "__main__":
    unittest.main()
