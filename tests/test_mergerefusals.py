"""Merge refusal records per PR (ticket 2266).

Each merge refusal is recorded in korapy state per PR and reason
(first seen, last seen, count); a repeat of the same reason updates
the record, a changed reason replaces it, and a merge or close
clears it. The snapshot attention band names refusals older than
`merge.refusal_max_age_s`. Fakes only: a temporary board store, an
in-memory forge, review records on disk under a temporary sessions
root. No `gh`, no network, no real state dir.
"""

import errno
import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from korapy import dashboard, drive, drivehub, merge
from korapy import forge as iface
from korapy import mergerefusals, snapshot
from korapy import reviewrecord
from tests.test_drive import stored
from tests.test_forge import FakeForge, make_pr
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
REF = f"{REPO}#{PR}"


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


def refusal(reason="tests", first_seen=NOW, last_seen=NOW, count=1):
    return {
        "repo": REPO,
        "pr": PR,
        "reason": reason,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "count": count,
    }


class PureUpdateTest(unittest.TestCase):
    def test_first_refusal_starts_a_count_of_one(self):
        got = mergerefusals.update({}, REPO, PR, "tests", NOW)
        self.assertEqual(
            got[REF],
            {
                "repo": REPO,
                "pr": PR,
                "reason": "tests",
                "first_seen": NOW,
                "last_seen": NOW,
                "count": 1,
            },
        )

    def test_repeat_reason_updates_last_seen_and_count(self):
        first = mergerefusals.update({}, REPO, PR, "tests", NOW)
        got = mergerefusals.update(first, REPO, PR, "tests", NOW + 60.0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[REF]["count"], 2)
        self.assertEqual(got[REF]["first_seen"], NOW)
        self.assertEqual(got[REF]["last_seen"], NOW + 60.0)
        self.assertEqual(got[REF]["reason"], "tests")

    def test_changed_reason_replaces_the_record(self):
        first = mergerefusals.update({}, REPO, PR, "tests", NOW)
        got = mergerefusals.update(first, REPO, PR, "checks", NOW + 60.0)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[REF]["count"], 1)
        self.assertEqual(got[REF]["reason"], "checks")
        self.assertEqual(got[REF]["first_seen"], NOW + 60.0)

    def test_other_prs_keep_their_records(self):
        first = mergerefusals.update({}, REPO, PR, "tests", NOW)
        got = mergerefusals.update(first, REPO, PR + 1, "tests", NOW)
        self.assertEqual(len(got), 2)


class ReasonFromChecksTest(unittest.TestCase):
    def test_failing_rows_name_the_reason_in_gate_order(self):
        checks = [
            merge.Check("lock", "ok", ""),
            merge.Check("tests", "fail", "no test"),
            merge.Check("checks", "fail", "red"),
            merge.Check("fork", "ok", ""),
        ]
        self.assertEqual(mergerefusals.reason_from_checks(checks), "tests+checks")

    def test_ok_skipped_and_pending_rows_never_name_a_refusal(self):
        checks = [
            merge.Check("lock", "ok", ""),
            merge.Check("tests", "ok", ""),
            merge.Check("checks", "pending", "waiting"),
            merge.Check("fork", "ok", ""),
        ]
        self.assertEqual(mergerefusals.reason_from_checks(checks), "")

    def test_fail_vocabulary_matches_the_merge_verb(self):
        self.assertEqual(mergerefusals.FAIL, merge.FAIL)


class StaleWindowTest(unittest.TestCase):
    def test_refusal_older_than_the_window_lists_with_ref_reason_and_age(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW + 100.0)}
        (row,) = mergerefusals.stale(records, NOW + 3700.0, 3600)
        self.assertEqual(row["ref"], REF)
        self.assertEqual(row["reason"], "tests")
        self.assertEqual(row["age_s"], 3700.0)
        self.assertEqual(row["count"], 1)

    def test_fresh_refusal_stays_quiet(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW)}
        self.assertEqual(mergerefusals.stale(records, NOW + 3599.0, 3600), [])

    def test_unusable_window_reads_the_default(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW)}
        for bad in (None, 0, -5, float("nan"), "hour"):
            self.assertEqual(
                mergerefusals.stale(records, NOW + 3700.0, bad),
                mergerefusals.stale(records, NOW + 3700.0, mergerefusals.DEFAULT_MAX_AGE_S),
            )

    def test_rows_sort_by_ref(self):
        records = {
            f"{REPO}#10": refusal(first_seen=NOW, last_seen=NOW),
            REF: refusal(first_seen=NOW, last_seen=NOW),
        }
        rows = mergerefusals.stale(records, NOW + 7200.0, 3600)
        self.assertEqual([row["ref"] for row in rows], [f"{REPO}#10", REF])

    def test_malformed_rows_never_list(self):
        records = {
            "bogus": {"reason": "tests"},
            REF: refusal(first_seen=NOW + 7100.0, last_seen=NOW + 7100.0),
        }
        self.assertEqual(mergerefusals.stale(records, NOW + 7200.0, 3600), [])

    def test_setting_default_is_one_hour(self):
        self.assertEqual(mergerefusals.DEFAULT_MAX_AGE_S, 3600)

    def test_dead_records_never_list(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW)}
        self.assertEqual(
            mergerefusals.stale(records, NOW + 25 * 3600.0, 3600),
            [],
        )

    def test_refusal_at_the_bound_still_lists(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW)}
        (row,) = mergerefusals.stale(records, NOW + 24 * 3600.0, 3600)
        self.assertEqual(row["ref"], REF)


class PruneTest(unittest.TestCase):
    def test_live_records_survive(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW + 100.0)}
        self.assertEqual(mergerefusals.prune(records, NOW + 3600.0, 3600), records)

    def test_dead_records_drop(self):
        live = refusal(first_seen=NOW, last_seen=NOW)
        dead = refusal(first_seen=NOW - 25 * 3600.0, last_seen=NOW - 25 * 3600.0)
        records = {REF: live, "acme/app#10": dead}
        self.assertEqual(mergerefusals.prune(records, NOW, 3600), {REF: live})

    def test_records_without_a_usable_stamp_drop(self):
        records = {REF: {"repo": REPO, "pr": PR, "reason": "tests", "count": 1}}
        self.assertEqual(mergerefusals.prune(records, NOW, 3600), {})

    def test_unusable_now_prunes_nothing(self):
        records = {REF: refusal(first_seen=NOW, last_seen=NOW)}
        self.assertEqual(mergerefusals.prune(records, "soon", 3600), records)

    def test_prune_never_mutates_its_input(self):
        dead = refusal(first_seen=NOW - 25 * 3600.0, last_seen=NOW - 25 * 3600.0)
        records = {REF: dead}
        self.assertEqual(mergerefusals.prune(records, NOW, 3600), {})
        self.assertEqual(records, {REF: dead})


class RecordIOTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-refusals-")
        self.addCleanup(tmp.cleanup)
        os.environ["KORAPY_STATE"] = os.path.join(os.path.realpath(tmp.name), "state")

    def test_missing_record_loads_empty(self):
        self.assertEqual(mergerefusals.load(), {})

    def test_record_then_clear_round_trips(self):
        mergerefusals.record(REPO, PR, "tests", now=NOW)
        self.assertEqual(mergerefusals.load()[REF]["count"], 1)
        mergerefusals.record(REPO, PR, "tests", now=NOW + 10.0)
        self.assertEqual(mergerefusals.load()[REF]["count"], 2)
        mergerefusals.clear(REPO, PR)
        self.assertEqual(mergerefusals.load(), {})

    def test_clearing_an_unknown_pr_keeps_the_rest(self):
        mergerefusals.record(REPO, PR, "tests", now=NOW)
        mergerefusals.clear(REPO, PR + 1)
        self.assertEqual(list(mergerefusals.load()), [REF])

    def test_corrupt_record_raises(self):
        target = mergerefusals.record_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with self.assertRaises(ValueError):
            mergerefusals.load()

    def test_future_schema_version_raises(self):
        target = mergerefusals.record_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"schema_version": 2, "refusals": {}}) + "\n")
        with self.assertRaises(ValueError):
            mergerefusals.load()

    def test_missing_schema_version_loads(self):
        target = mergerefusals.record_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        entry = refusal()
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"refusals": {REF: entry}}) + "\n")
        self.assertEqual(mergerefusals.load(), {REF: entry})

    def test_record_prunes_dead_records(self):
        mergerefusals.record(REPO, PR, "tests", now=NOW)
        mergerefusals.record(REPO, PR + 1, "tests", now=NOW + 25 * 3600.0)
        records = mergerefusals.load()
        self.assertEqual(list(records), [f"{REPO}#{PR + 1}"])

    def test_record_keeps_live_records(self):
        mergerefusals.record(REPO, PR, "tests", now=NOW)
        mergerefusals.record(REPO, PR + 1, "tests", now=NOW + 3600.0)
        records = mergerefusals.load()
        self.assertEqual(sorted(records), sorted([REF, f"{REPO}#{PR + 1}"]))

    def test_record_with_wider_window_keeps_rows_default_pruning_drops(self):
        mergerefusals.record(REPO, PR, "tests", now=NOW)
        mergerefusals.record(REPO, PR + 1, "tests", now=NOW + 30 * 3600.0, max_age_s=7200)
        records = mergerefusals.load()
        self.assertEqual(sorted(records), sorted([REF, f"{REPO}#{PR + 1}"]))
        rows = mergerefusals.stale(records, NOW + 30 * 3600.0, 7200)
        self.assertEqual([row["ref"] for row in rows], [REF])

    def test_note_refusal_forwards_the_configured_window(self):
        checks = [merge.Check("tests", merge.FAIL, "the tests are failing")]
        with mock.patch.object(mergerefusals, "record") as record:
            drivehub._note_refusal(REPO, PR, checks, NOW, max_age_s=7200)
        record.assert_called_once_with(REPO, PR, "tests", now=NOW, max_age_s=7200)


class DriveStepTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-pipeline-refusals-")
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

    def step(self, store, claim, fake, tracker, *, now=NOW, **fields):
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
            now=now,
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

    def test_repeated_refusal_updates_one_record(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        tracker = FakeTracker()
        stage, _, _, _ = self.step(store, claim, self.fake(files=()), tracker, now=NOW)
        self.assertEqual(stage, "stuck")
        store.pipeline_set(REPO, NUMBER, "merging", now=NOW + 10.0)
        stage, _, _, _ = self.step(store, claim, self.fake(files=()), tracker, now=NOW + 70.0)
        self.assertEqual(stage, "stuck")
        records = mergerefusals.load()
        self.assertEqual(list(records), [REF])
        self.assertEqual(records[REF]["count"], 2)
        self.assertEqual(records[REF]["reason"], "tests")
        self.assertEqual(records[REF]["first_seen"], NOW)
        self.assertEqual(records[REF]["last_seen"], NOW + 70.0)

    def test_configured_window_keeps_a_30_hour_old_refusal(self):
        old = NOW - 30 * 3600.0
        mergerefusals.record(REPO, PR, "tests", now=old, max_age_s=7200)
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        stage, _, _, _ = self.step(
            store, claim, self.fake(files=()), FakeTracker(), now=NOW, max_age_s=7200
        )
        self.assertEqual(stage, "stuck")
        records = mergerefusals.load()
        self.assertEqual(records[REF]["count"], 2)
        self.assertEqual(records[REF]["first_seen"], old)

    def test_changed_reason_replaces_the_record(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        tracker = FakeTracker()
        stage, _, _, _ = self.step(store, claim, self.fake(files=()), tracker, now=NOW)
        self.assertEqual(stage, "stuck")
        self.assertEqual(mergerefusals.load()[REF]["reason"], "tests")
        store.pipeline_set(REPO, NUMBER, "merging", now=NOW + 10.0)
        stage, _, _, _ = self.step(
            store,
            claim,
            self.fake(body="no link here"),
            tracker,
            now=NOW + 70.0,
        )
        self.assertEqual(stage, "stuck")
        records = mergerefusals.load()
        self.assertEqual(list(records), [REF])
        self.assertEqual(records[REF]["reason"], "objectives")
        self.assertEqual(records[REF]["count"], 1)
        self.assertEqual(records[REF]["first_seen"], NOW + 70.0)

    def test_merge_clears_the_record(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        tracker = FakeTracker()
        stage, _, _, _ = self.step(store, claim, self.fake(files=()), tracker, now=NOW)
        self.assertEqual(stage, "stuck")
        self.assertEqual(list(mergerefusals.load()), [REF])
        store.pipeline_set(REPO, NUMBER, "merging", now=NOW + 10.0)
        stage, _, _, _ = self.step(store, claim, self.fake(), tracker, now=NOW + 70.0)
        self.assertEqual(stage, "done")
        self.assertEqual(mergerefusals.load(), {})

    def test_failed_checks_record_and_return_to_verdict_ready(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        tracker = FakeTracker()
        fake = self.fake(checks_state="failing")
        stage, _, _, _ = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "verdict_ready")
        records = mergerefusals.load()
        self.assertEqual(records[REF]["reason"], "checks")
        self.assertEqual(records[REF]["count"], 1)

    def test_timeout_records_unreachable_never_a_refusal(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        fake = self.fake()

        def timed_out(repo, number, *, head_sha, method):
            raise iface.ForgeError("gh timed out after 30s")

        fake.merge = timed_out
        tracker = FakeTracker()
        stage, _, err, _ = self.step(store, claim, fake, tracker)
        self.assertEqual(stage, "merging")
        self.assertIn("unreachable", err)
        self.assertEqual(mergerefusals.load(), {})

    def test_torn_record_never_fails_the_pass(self):
        target = mergerefusals.record_path()
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("{torn")
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        stage, _, _, _ = self.step(
            store, claim, self.fake(files=()), tracker=FakeTracker(), now=NOW
        )
        self.assertEqual(stage, "stuck")

    def test_closed_pr_clears_the_record(self):
        store, claim = self.seed_merging()
        self.addCleanup(store.close)
        tracker = FakeTracker()
        stage, _, _, _ = self.step(store, claim, self.fake(files=()), tracker, now=NOW)
        self.assertEqual(stage, "stuck")
        self.assertEqual(list(mergerefusals.load()), [REF])
        store.pipeline_set(REPO, NUMBER, "merging", now=NOW + 10.0)
        closed = self.fake()
        pr = closed.pulls[(REPO, PR)]
        closed.pulls[(REPO, PR)] = pr._replace(state=iface.CLOSED)
        self.step(store, claim, closed, tracker, now=NOW + 70.0)
        self.assertEqual(mergerefusals.load(), {})


class CandidateRunTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-candidate-refusals-")
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.sessions = os.path.join(self.tmp, "sessions")
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp, "state")
        os.environ["KORAPY_SESSIONS"] = self.sessions
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp, "config")
        record_head(self.sessions)

    def candidate(self):
        return drive.MergeCandidate("proj", SHORT, NUMBER, REPO, PR, HEAD)

    def fake(self, **fields):
        pulls = [
            make_pr(
                repo=REPO,
                number=PR,
                base_sha=BASE,
                head_sha=HEAD,
                body="Closes #7",
                checks_state="passing",
            )
        ]
        return FakeForge(pulls=pulls, files={(REPO, PR): ("tests/test_x.py",)})

    def test_refused_candidate_records(self):
        fake = self.fake()
        fake.files[(REPO, PR)] = ()
        outcome = drivehub.merge_candidate_run(self.candidate(), fake)
        self.assertFalse(outcome.merged)
        records = mergerefusals.load()
        self.assertEqual(records[REF]["reason"], "tests")
        self.assertEqual(records[REF]["count"], 1)

    def test_candidate_run_passes_the_configured_window(self):
        old = time.time() - 30 * 3600.0
        mergerefusals.record(REPO, PR, "tests", now=old, max_age_s=7200)
        fake = self.fake()
        fake.files[(REPO, PR)] = ()
        outcome = drivehub.merge_candidate_run(self.candidate(), fake, max_age_s=7200)
        self.assertFalse(outcome.merged)
        records = mergerefusals.load()
        self.assertEqual(records[REF]["count"], 2)
        self.assertEqual(records[REF]["first_seen"], old)

    def test_landed_candidate_clears(self):
        fake = self.fake()
        fake.files[(REPO, PR)] = ()
        drivehub.merge_candidate_run(self.candidate(), fake)
        self.assertEqual(list(mergerefusals.load()), [REF])
        outcome = drivehub.merge_candidate_run(self.candidate(), self.fake())
        self.assertTrue(outcome.merged)
        self.assertEqual(mergerefusals.load(), {})

    def test_unreachable_candidate_records_nothing(self):
        fake = self.fake()
        fake.fail.add("merge")
        outcome = drivehub.merge_candidate_run(self.candidate(), fake)
        self.assertFalse(outcome.merged)
        self.assertTrue(outcome.error)
        self.assertEqual(mergerefusals.load(), {})

    def test_lock_race_records_nothing(self):
        def busy(fd, op):
            raise OSError(errno.EWOULDBLOCK, "another merger holds the lock")

        with mock.patch.object(merge, "_flock", busy):
            outcome = drivehub.merge_candidate_run(self.candidate(), self.fake())
        self.assertFalse(outcome.merged)
        self.assertTrue(outcome.error)
        self.assertEqual(mergerefusals.load(), {})


class AttentionTest(unittest.TestCase):
    def test_stale_refusal_lists_in_attention_with_row_and_age(self):
        doc = snapshot.build(
            NOW + 7200.0,
            HOST,
            [],
            {},
            {
                "admission.total_cap": 1,
                "admission.repo_cap": 1,
                "registry.count_toward_cap": True,
            },
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            tickets_view=[],
            mergerefusals_view={REF: refusal(first_seen=NOW, last_seen=NOW)},
            merge_refusal_max_age_s=3600,
        )
        (row,) = doc["attention"]["merge_refusals"]
        self.assertEqual(row["ref"], REF)
        self.assertEqual(row["reason"], "tests")
        self.assertEqual(row["age_s"], 7200.0)

    def test_fresh_refusal_stays_out_of_attention(self):
        doc = snapshot.build(
            NOW + 100.0,
            HOST,
            [],
            {},
            {
                "admission.total_cap": 1,
                "admission.repo_cap": 1,
                "registry.count_toward_cap": True,
            },
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            tickets_view=[],
            mergerefusals_view={REF: refusal(first_seen=NOW, last_seen=NOW)},
            merge_refusal_max_age_s=3600,
        )
        self.assertEqual(doc["attention"]["merge_refusals"], [])

    def test_missing_refusals_read_unknown(self):
        self.assertEqual(dashboard.attention([], None, "unknown")["merge_refusals"], "unknown")
        self.assertEqual(dashboard.attention([])["merge_refusals"], "unknown")

    def test_broken_refusals_read_unknown_never_error(self):
        got = dashboard.attention([], None, "unknown", ValueError("torn"))
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["merge_refusals"], "unknown")


if __name__ == "__main__":
    unittest.main()
