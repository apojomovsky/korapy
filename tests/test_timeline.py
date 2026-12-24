"""`GET /v1/timeline`: one ticket's progress steps with real times.

Offline: every source is faked data (tracker item, board claim,
drive-journal entries, registry entries, review records, pull info,
check rollup) or a refusing fake; production-reader tests patch the
reader seams the way `ProductionTailWiring` does. No `gh`, no
systemd, no network beyond loopback, no real state dirs.
"""

import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest import mock

from korapy import launch, projects, settings, timeline
from tests.test_serve import FakeBuilder, ServeCase, T0 as SERVER_NOW, healthy_doc

T = 1700000000.0
T0 = T
T1 = T + 100.0
T2 = T + 500.0
T3 = T + 600.0
T4 = T + 900.0
T5 = T + 1200.0
T6 = T + 1500.0
T7 = T + 2000.0
NOW = T + 2500.0


def bundle(**over):
    """A timeline bundle with sane defaults; override any field."""
    doc = {
        "ticket": {
            "repo": "app",
            "tracker_repo": "acme/app",
            "number": 7,
            "title": "Fix the thing",
            "state": "open",
            "created_at": T,
            "updated_at": None,
            "closed_reason": None,
        },
        "claim_at": None,
        "claim_agent": None,
        "journal": [],
        "agents": [],
        "records": [],
        "pull": {},
        "checks": None,
        "resume_max": 3,
        "resume_backoff_s": 600.0,
        "fix_threshold": "normal",
        "ui_required": False,
    }
    doc.update(over)
    return doc


def main_steps(doc):
    """The first row per step key, in document order."""
    seen = {}
    for row in doc["steps"]:
        seen.setdefault(row["key"], row)
    return seen


def sub_rows(doc):
    """The per-round rows under the fixes step."""
    return [row for row in doc["steps"] if row["key"] == "fixes"][1:]


def check_shape(test, doc, now=NOW):
    """The reply contract every timeline document keeps."""
    test.assertEqual(doc["schema"], timeline.TIMELINE_SCHEMA)
    test.assertIn("partial", doc)
    test.assertIsInstance(doc["partial"], bool)
    test.assertEqual(doc["ref"], "app#7")
    test.assertIsInstance(doc["title"], str)
    test.assertEqual(doc["as_of"], now)
    keys = [row["key"] for row in doc["steps"] if row["key"] in timeline.STEPS]
    firsts = [key for key in timeline.STEPS if key in keys]
    test.assertEqual(firsts, list(timeline.STEPS))
    for row in doc["steps"]:
        test.assertIn(row["state"], timeline.STATES)
        test.assertIsInstance(row["detail"], str)
        test.assertLessEqual(len(row["detail"]), timeline.DETAIL_MAX)
        if "at" in row:
            test.assertIsInstance(row["at"], (int, float))
        if "until" in row:
            test.assertIsInstance(row["until"], (int, float))
            if "at" in row:
                test.assertGreaterEqual(row["until"], row["at"])
        if "date" in row:
            test.assertRegex(row["date"], r"^\d{4}-\d{2}-\d{2}$")
    test.assertLessEqual(len(doc["events"]), timeline.MAX_EVENTS)
    for event in doc["events"]:
        test.assertIn("at", event)
        test.assertIn("first_at", event)
        test.assertIsInstance(event["text"], str)
        test.assertLessEqual(len(event["text"]), timeline.DETAIL_MAX)
        test.assertIsInstance(event["count"], int)
        test.assertGreaterEqual(event["count"], 1)
        if "date" in event:
            test.assertRegex(event["date"], r"^\d{4}-\d{2}-\d{2}$")
    test.assertIsInstance(doc["truncated"], bool)


def agent(agent_id, role, started, ended=None, outcome=None):
    return {
        "agent": agent_id,
        "role": role,
        "started_at": started,
        "ended_at": ended,
        "outcome": outcome,
    }


def record(reviewer, verdict, at, findings=(), author="worker-1"):
    return {
        "verdict": verdict,
        "at": at,
        "reviewer": reviewer,
        "author": author,
        "findings": [{"severity": severity} for severity in findings],
    }


def journal_event(
    event,
    at,
    code=None,
    reason=None,
    agent=None,
    kind=None,
    cause=None,
    outcome=None,
    ticket="acme/app#7",
):
    entry = {"event": event, "at": at, "ticket": ticket}
    if code is not None:
        entry["code"] = code
    if reason is not None:
        entry["reason"] = reason
    if agent is not None:
        entry["agent"] = agent
    if kind is not None:
        entry["kind"] = kind
    if cause is not None:
        entry["cause"] = cause
    if outcome is not None:
        entry["outcome"] = outcome
    return entry


class NeverStarted(unittest.TestCase):
    def test_filed_done_everything_else_pending(self):
        doc = timeline.build_timeline(bundle(), NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "done")
        self.assertEqual(steps["filed"]["at"], T)
        self.assertNotIn("approx", steps["filed"])
        self.assertEqual(steps["ready"]["state"], "next")
        self.assertEqual(steps["ready"]["detail"], "not seen yet")
        self.assertEqual(steps["taken"]["state"], "waiting")
        self.assertEqual(steps["worker"]["state"], "waiting")
        self.assertEqual(steps["pull"]["state"], "waiting")
        self.assertEqual(steps["review"]["state"], "unknown")
        self.assertEqual(steps["fixes"]["state"], "unknown")
        self.assertNotIn("count", steps["fixes"])
        self.assertEqual(steps["ui_review"]["state"], "na")
        self.assertEqual(steps["checks"]["state"], "waiting")
        self.assertEqual(steps["approved"]["state"], "unknown")
        self.assertEqual(steps["merged"]["state"], "waiting")
        self.assertEqual(steps["closed"]["state"], "waiting")
        self.assertEqual(doc["events"], [])
        self.assertFalse(doc["truncated"])
        self.assertEqual(sub_rows(doc), [])

    def test_filed_unknown_without_created_time(self):
        ticket = dict(bundle()["ticket"], created_at=None)
        doc = timeline.build_timeline(bundle(ticket=ticket), NOW)
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "unknown")
        self.assertNotIn("at", steps["filed"])


class WorkerRunningNoPull(unittest.TestCase):
    def run_case(self, **over):
        journal = [journal_event("start", T1, kind="start", reason="started")]
        agents = [agent("worker-1", "worker", T1)]
        doc = timeline.build_timeline(
            bundle(
                claim_at=T1,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
                **over,
            ),
            NOW,
        )
        check_shape(self, doc)
        return doc

    def test_current_step_is_the_worker(self):
        doc = self.run_case()
        steps = main_steps(doc)
        for row in doc["steps"]:
            self.assertNotIn("date", row)
        for event in doc["events"]:
            self.assertNotIn("date", event)
        self.assertEqual(steps["filed"], {**steps["filed"], "state": "done", "at": T})
        self.assertEqual(steps["ready"]["state"], "done")
        self.assertEqual(steps["ready"]["at"], T1)
        self.assertTrue(steps["ready"]["approx"])
        self.assertEqual(steps["taken"]["state"], "done")
        self.assertEqual(steps["taken"]["detail"], "claimed by worker 1")
        self.assertEqual(steps["worker"]["state"], "now")
        self.assertEqual(steps["worker"]["at"], T1)
        self.assertEqual(steps["worker"]["detail"], "worker 1 running")
        self.assertEqual(steps["pull"]["state"], "next")
        self.assertEqual(steps["checks"]["state"], "waiting")

    def test_resume_count_rides_the_worker_detail(self):
        journal = [
            journal_event("start", T1, kind="start", reason="started"),
            dict(journal_event("worker-resume", T2, agent="worker-1"), outcome="failed"),
        ]
        agents = [agent("worker-1", "worker", T1)]
        doc = timeline.build_timeline(
            bundle(claim_at=T1, claim_agent="worker-1", journal=journal, agents=agents), NOW
        )
        steps = main_steps(doc)
        self.assertEqual(steps["worker"]["detail"], "worker 1 running, resumed 1 of 3")

    def test_released_claim_keeps_the_taken_time(self):
        journal = [
            journal_event("start", T1, kind="start", reason="started"),
            journal_event("release", T2, agent="worker-1"),
        ]
        agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
        doc = timeline.build_timeline(
            bundle(journal=journal, agents=agents, claim_at=None, claim_agent=None), NOW
        )
        steps = main_steps(doc)
        self.assertEqual(steps["taken"]["state"], "done")
        self.assertEqual(steps["taken"]["at"], T1)
        self.assertEqual(steps["taken"]["detail"], "claimed, released")

    def test_taken_reports_the_take_not_the_spawn_delay(self):
        spawn = T1 + 60.0
        journal = [journal_event("start", T1, kind="start", reason="started")]
        agents = [agent("worker-1", "worker", spawn)]
        doc = timeline.build_timeline(
            bundle(
                claim_at=T1,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
            ),
            NOW,
        )
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["taken"]["state"], "done")
        self.assertEqual(steps["taken"]["at"], T1)
        self.assertEqual(steps["taken"]["until"], spawn)
        self.assertEqual(steps["ready"]["until"], T1)
        self.assertEqual(steps["worker"]["at"], spawn)


class HeldBehindRedBranch(unittest.TestCase):
    def test_waiting_names_the_block_and_folds(self):
        journal = [
            journal_event("skip", T1, code="branch-green", reason="acme/app#7: branch red"),
            journal_event("skip", T2, code="branch-green", reason="acme/app#7: branch red"),
            journal_event("skip", T2 + 10.0, code="hold", reason="acme/app#7: held"),
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["state"], "next")
        self.assertEqual(steps["ready"]["at"], T1)
        self.assertTrue(steps["ready"]["approx"])
        self.assertEqual(steps["ready"]["detail"], "waiting: hold")
        self.assertEqual(steps["taken"]["state"], "waiting")
        kinds = [(event["kind"], event["count"]) for event in doc["events"]]
        self.assertEqual(kinds, [("wait", 2), ("wait", 1)])
        self.assertFalse(doc["truncated"])

    def test_unrelated_codes_do_not_count_as_waits(self):
        journal = [journal_event("skip", T1, code="row", reason="acme/app#7: withdrawn")]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["state"], "next")
        self.assertEqual(steps["ready"]["detail"], "not seen yet")
        self.assertEqual(len(doc["events"]), 1)


class RetakenTicket(unittest.TestCase):
    DAY2 = T + 6400.0  # 2023-11-15T00:00:00Z, the UTC midnight after T
    W0 = T + 100.0
    A1 = T + 200.0
    R1 = T + 300.0
    A2 = T + 400.0
    R2 = T + 500.0
    A3 = DAY2 + 900.0
    NOW2 = T + 9000.0

    def run_case(self, **over):
        journal = [
            journal_event("skip", self.W0, code="cap", reason="acme/app#7: cap, skipped"),
            journal_event("start", self.A1, kind="start", reason="started"),
            journal_event("release", self.R1, agent="worker-1"),
            journal_event("start", self.A2, kind="start", reason="started"),
            journal_event("release", self.R2, agent="worker-1"),
            journal_event("start", self.A3, kind="start", reason="started"),
        ]
        agents = [agent("worker-1", "worker", self.A3)]
        doc = timeline.build_timeline(
            bundle(
                claim_at=self.A3,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
                **over,
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        return doc

    def test_ready_ends_at_the_first_productive_take(self):
        steps = main_steps(self.run_case())
        self.assertEqual(steps["ready"]["state"], "done")
        self.assertEqual(steps["ready"]["at"], self.W0)
        self.assertEqual(steps["ready"]["until"], self.A3)
        self.assertEqual(steps["ready"]["until"] - steps["ready"]["at"], self.A3 - self.W0)

    def test_taken_and_worker_report_the_productive_take(self):
        steps = main_steps(self.run_case())
        self.assertEqual(steps["taken"]["state"], "done")
        self.assertEqual(steps["taken"]["at"], self.A3)
        self.assertEqual(steps["taken"]["until"], self.A3)
        self.assertEqual(steps["taken"]["detail"], "claimed by worker 1")
        self.assertEqual(steps["worker"]["state"], "now")
        self.assertEqual(steps["worker"]["at"], self.A3)

    def test_day_crossing_rows_carry_the_date(self):
        doc = self.run_case()
        steps = main_steps(doc)
        self.assertEqual(steps["filed"].get("date"), "2023-11-14")
        self.assertNotIn("date", steps["ready"])
        self.assertEqual(steps["taken"].get("date"), "2023-11-15")
        self.assertNotIn("date", steps["worker"])
        days = [(event["kind"], event["count"], event.get("date")) for event in doc["events"]]
        self.assertEqual(
            days,
            [
                ("wait", 1, "2023-11-14"),
                ("release", 2, None),
                ("start", 3, "2023-11-15"),
            ],
        )

    def test_pull_open_proves_an_earlier_take(self):
        doc = self.run_case(pull={"number": 12, "state": "open", "opened_at": self.A1})
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["until"], self.A1)
        self.assertEqual(steps["taken"]["at"], self.A3)

    def test_second_worker_restores_the_take_handoff(self):
        journal = [
            journal_event("skip", self.W0, code="cap", reason="acme/app#7: cap, skipped"),
            journal_event("start", self.A1, kind="start", reason="started"),
            journal_event("release", self.R1, agent="worker-1"),
            journal_event("start", self.A3, kind="start", reason="started"),
        ]
        agents = [
            agent("worker-1", "worker", self.A1 + 50.0, ended=self.R2, outcome="ok"),
            agent("worker-2", "worker", self.A3),
        ]
        doc = timeline.build_timeline(
            bundle(
                claim_at=self.A3,
                claim_agent="worker-2",
                journal=journal,
                agents=agents,
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["until"], self.A1)
        self.assertEqual(steps["taken"]["at"], self.A3)
        self.assertEqual(steps["taken"]["until"], self.A3)
        self.assertEqual(steps["taken"]["detail"], "claimed by worker 2")
        self.assertEqual(steps["worker"]["state"], "now")
        self.assertEqual(steps["worker"]["at"], self.A3)

    def test_release_stamped_at_the_retake_closes_the_old_claim(self):
        journal = [
            journal_event("start", self.A1, kind="start", reason="started"),
            journal_event("release", self.A2, agent="worker-1"),
            journal_event("start", self.A2, kind="start", reason="started"),
        ]
        agents = [agent("worker-1", "worker", self.A3)]
        doc = timeline.build_timeline(
            bundle(
                claim_at=self.A3,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["until"], self.A2)
        self.assertEqual(steps["taken"]["at"], self.A3)
        self.assertEqual(steps["taken"]["until"], self.A3)

    def test_pull_opened_before_all_takes_clamps_ready(self):
        doc = timeline.build_timeline(
            bundle(
                claim_at=self.A3,
                claim_agent="worker-1",
                journal=[],
                agents=[],
                pull={"number": 12, "state": "open", "opened_at": self.A1},
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["until"], self.A1)
        self.assertEqual(steps["ready"]["at"], self.A1)
        self.assertEqual(steps["taken"]["at"], self.A3)
        self.assertNotIn("until", steps["taken"])

    def test_worker_alone_marks_the_take(self):
        doc = timeline.build_timeline(
            bundle(
                claim_at=None,
                claim_agent=None,
                journal=[],
                agents=[agent("worker-1", "worker", self.A1)],
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        steps = main_steps(doc)
        self.assertEqual(steps["taken"]["at"], self.A1)
        self.assertEqual(steps["taken"]["until"], self.A1)

    def test_pull_alone_marks_the_take(self):
        doc = timeline.build_timeline(
            bundle(
                claim_at=None,
                claim_agent=None,
                journal=[],
                agents=[],
                pull={"number": 12, "state": "open", "opened_at": self.A1},
            ),
            self.NOW2,
        )
        check_shape(self, doc, now=self.NOW2)
        steps = main_steps(doc)
        self.assertEqual(steps["ready"]["until"], self.A1)
        self.assertEqual(steps["taken"]["at"], self.A1)


class InReviewTwoFixRounds(unittest.TestCase):
    def run_case(self):
        journal = [
            journal_event("start", T1, kind="start", reason="started"),
            journal_event("release", T2, agent="worker-1"),
        ]
        agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
        records = [
            record("reviewer-a", "block", T4, ["normal", "normal"]),
            record("reviewer-b", "block", T5, ["high"]),
        ]
        pull = {"number": 12, "state": "open", "opened_at": T3}
        checks = {"state": "pending", "pending": 2}
        doc = timeline.build_timeline(
            bundle(
                claim_at=T1,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
                records=records,
                pull=pull,
                checks=checks,
            ),
            NOW,
        )
        check_shape(self, doc)
        return doc

    def test_review_and_fixes_are_current(self):
        steps = main_steps(self.run_case())
        self.assertEqual(steps["worker"]["state"], "done")
        self.assertEqual(steps["pull"]["state"], "done")
        self.assertEqual(steps["pull"]["detail"], "pull 12 open")
        self.assertEqual(steps["pull"]["until"], T4)
        self.assertEqual(steps["review"]["state"], "now")
        self.assertEqual(steps["review"]["detail"], "block by reviewer r2, 1 finding")
        self.assertEqual(steps["fixes"]["state"], "now")
        self.assertEqual(steps["fixes"]["count"], 2)
        self.assertEqual(steps["fixes"]["detail"], "2 review rounds, 2 wanted fixes")
        self.assertEqual(steps["fixes"]["at"], T4)
        self.assertEqual(steps["approved"]["state"], "now")
        self.assertEqual(steps["approved"]["detail"], "changes wanted by reviewer r2")
        self.assertEqual(steps["checks"]["state"], "now")
        self.assertEqual(steps["checks"]["detail"], "2 pending")
        self.assertTrue(steps["checks"]["approx"])
        self.assertEqual(steps["merged"]["state"], "next")

    def test_each_round_gets_its_own_row(self):
        rows = sub_rows(self.run_case())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[0]["at"], T4)
        self.assertEqual(rows[0]["detail"], "round 1 of 2: block by reviewer r1, 2 findings")
        self.assertEqual(rows[1]["state"], "failed")
        self.assertEqual(rows[1]["detail"], "round 2 of 2: block by reviewer r2, 1 finding")
        self.assertNotIn("count", rows[0])

    def test_review_events_carry_verdict_time_reviewer_and_findings(self):
        doc = self.run_case()
        reviews = [event for event in doc["events"] if event["kind"] == "review"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0]["at"], T4)
        self.assertEqual(reviews[0]["text"], "block by reviewer r1, 2 findings")
        self.assertEqual(reviews[1]["text"], "block by reviewer r2, 1 finding")


class ApprovingFinalRound(unittest.TestCase):
    def run_case(self):
        journal = [
            journal_event("start", T1, kind="start", reason="started"),
            journal_event("release", T2, agent="worker-1"),
        ]
        agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
        records = [
            record("reviewer-a", "block", T4, ["normal"]),
            record("reviewer-b", "approve-with-findings", T5, ["low"]),
            record("reviewer-c", "approve", T6, []),
        ]
        pull = {"number": 12, "state": "open", "opened_at": T3}
        doc = timeline.build_timeline(
            bundle(
                claim_at=T1,
                claim_agent="worker-1",
                journal=journal,
                agents=agents,
                records=records,
                pull=pull,
                checks={"state": "pending", "pending": 2},
            ),
            NOW,
        )
        check_shape(self, doc)
        return doc

    def test_only_the_change_wanting_round_fails(self):
        rows = sub_rows(self.run_case())
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["state"], "failed")
        self.assertEqual(rows[1]["state"], "done")
        self.assertEqual(
            rows[1]["detail"], "round 2 of 3: approve-with-findings by reviewer r2, 1 finding"
        )
        self.assertEqual(rows[2]["state"], "done")
        self.assertEqual(rows[2]["detail"], "round 3 of 3: approve by reviewer r3, 0 findings")

    def test_parent_steps_read_done_when_the_last_round_approves(self):
        steps = main_steps(self.run_case())
        self.assertEqual(steps["fixes"]["state"], "done")
        self.assertEqual(steps["fixes"]["count"], 3)
        self.assertEqual(steps["fixes"]["detail"], "3 review rounds, 1 wanted fix")
        self.assertEqual(steps["review"]["state"], "done")
        self.assertEqual(steps["approved"]["state"], "done")
        self.assertEqual(steps["approved"]["detail"], "approved by reviewer r3")


class MergedTicket(unittest.TestCase):
    def run_case(self, **over):
        ticket = {
            "repo": "app",
            "tracker_repo": "acme/app",
            "number": 7,
            "title": "Fix the thing",
            "state": "closed",
            "created_at": T,
            "updated_at": T7,
            "closed_reason": None,
        }
        journal = [
            journal_event("start", T1, kind="start", reason="started"),
            journal_event("release", T6, agent="worker-1"),
        ]
        agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
        records = [record("reviewer-a", "approve", T4, [])]
        pull = {"number": 12, "state": "merged", "opened_at": T3, "merged_at": T6}
        params = {
            "ticket": ticket,
            "journal": journal,
            "agents": agents,
            "records": records,
            "pull": pull,
            "checks": {"state": "passing", "pending": 0},
        }
        params.update(over)
        doc = timeline.build_timeline(bundle(**params), NOW)
        check_shape(self, doc)
        return doc

    def test_every_step_is_done(self):
        steps = main_steps(self.run_case())
        self.assertEqual(steps["filed"]["state"], "done")
        self.assertEqual(steps["filed"]["until"], T1)
        self.assertEqual(steps["ready"]["detail"], "no wait")
        self.assertEqual(steps["taken"]["detail"], "claimed, released")
        self.assertEqual(steps["worker"]["detail"], "worker 1 finished (ok)")
        self.assertEqual(steps["pull"]["detail"], "pull 12 merged")
        self.assertEqual(steps["review"]["state"], "done")
        self.assertEqual(steps["review"]["detail"], "approve by reviewer r1, 0 findings")
        self.assertEqual(steps["fixes"]["state"], "done")
        self.assertEqual(steps["fixes"]["count"], 1)
        self.assertEqual(steps["fixes"]["detail"], "1 review round, 0 wanted fixes")
        self.assertEqual(steps["approved"]["state"], "done")
        self.assertEqual(steps["approved"]["detail"], "approved by reviewer r1")
        self.assertEqual(steps["approved"]["until"], T6)
        self.assertEqual(steps["checks"]["state"], "done")
        self.assertEqual(steps["merged"]["state"], "done")
        self.assertEqual(steps["merged"]["at"], T6)
        self.assertEqual(steps["merged"]["until"], T7)
        self.assertEqual(steps["closed"]["state"], "done")
        self.assertEqual(steps["closed"]["at"], T7)
        self.assertTrue(steps["closed"]["approx"])
        self.assertEqual(steps["closed"]["detail"], "closed")

    def test_close_reason_rides_the_closed_detail(self):
        ticket = dict(bundle()["ticket"])
        ticket.update(state="closed", updated_at=T7, closed_reason="duplicate")
        doc = timeline.build_timeline(bundle(ticket=ticket), NOW)
        self.assertEqual(main_steps(doc)["closed"]["detail"], "duplicate")

    def test_merged_without_records_leaves_review_unknown(self):
        doc = self.run_case(records=[], checks=None)
        steps = main_steps(doc)
        self.assertEqual(steps["review"]["state"], "unknown")
        self.assertEqual(steps["fixes"]["state"], "unknown")
        self.assertEqual(steps["approved"]["state"], "unknown")
        self.assertEqual(steps["checks"]["state"], "unknown")

    def test_merged_with_pending_rollup_is_done_at_the_merge_time(self):
        doc = self.run_case(checks={"state": "pending", "pending": 0})
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["checks"]["state"], "done")
        self.assertEqual(steps["checks"]["detail"], "0 pending")
        self.assertEqual(steps["checks"]["at"], T6)
        self.assertNotIn("approx", steps["checks"])

    def test_merged_pending_without_a_merge_time_is_unknown(self):
        pull = {"number": 12, "state": "merged", "opened_at": T3}
        doc = self.run_case(pull=pull, checks={"state": "pending", "pending": 2})
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["checks"]["state"], "unknown")
        self.assertEqual(steps["checks"]["detail"], "2 pending")
        self.assertNotIn("at", steps["checks"])


class ClosedNotMerged(unittest.TestCase):
    def test_unknown_pull_leaves_review_steps_unknown(self):
        ticket = {
            "repo": "app",
            "tracker_repo": "acme/app",
            "number": 7,
            "title": "Fix the thing",
            "state": "closed",
            "created_at": None,
            "updated_at": T2,
            "closed_reason": None,
        }
        doc = timeline.build_timeline(bundle(ticket=ticket, pull=None), NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        for key in ("review", "fixes", "approved"):
            with self.subTest(step=key):
                self.assertEqual(steps[key]["state"], "unknown", key)
        self.assertEqual(steps["pull"]["state"], "unknown")
        self.assertEqual(steps["merged"]["state"], "unknown")

    def test_bypassed_steps_are_skipped(self):
        ticket = {
            "repo": "app",
            "tracker_repo": "acme/app",
            "number": 7,
            "title": "Fix the thing",
            "state": "closed",
            "created_at": None,
            "updated_at": T2,
            "closed_reason": None,
        }
        doc = timeline.build_timeline(bundle(ticket=ticket), NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "unknown")
        for key in ("ready", "taken", "worker", "pull", "review", "fixes", "approved", "merged"):
            with self.subTest(step=key):
                self.assertEqual(steps[key]["state"], "skipped", key)
        self.assertEqual(steps["checks"]["state"], "skipped")
        self.assertEqual(steps["closed"]["state"], "done")
        self.assertEqual(steps["closed"]["at"], T2)
        self.assertTrue(steps["closed"]["approx"])
        self.assertEqual(doc["events"], [])
        self.assertFalse(doc["truncated"])


class RepeatFolding(unittest.TestCase):
    def test_forty_identical_skips_are_one_event(self):
        journal = [
            journal_event("skip", T + n, code="cap", reason="acme/app#7: cap, skipped")
            for n in range(40)
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        self.assertEqual(len(doc["events"]), 1)
        event = doc["events"][0]
        self.assertEqual(event["kind"], "wait")
        self.assertEqual(event["count"], 40)
        self.assertEqual(event["first_at"], T)
        self.assertEqual(event["at"], T + 39)
        self.assertFalse(doc["truncated"])

    def test_same_code_folds_whatever_the_reason_says(self):
        journal = [
            journal_event("skip", T1, code="cap", reason="one"),
            journal_event("skip", T2, code="cap", reason="two"),
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        self.assertEqual(len(doc["events"]), 1)
        self.assertEqual(doc["events"][0]["kind"], "wait")
        self.assertEqual(doc["events"][0]["text"], "wait: cap")
        self.assertEqual(doc["events"][0]["count"], 2)

    def test_different_codes_do_not_fold(self):
        journal = [
            journal_event("skip", T1, code="cap", reason="one"),
            journal_event("skip", T2, code="hold", reason="one"),
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        self.assertEqual([event["count"] for event in doc["events"]], [1, 1])
        self.assertEqual([event["text"] for event in doc["events"]], ["wait: cap", "wait: hold"])

    def test_distinct_hostile_wait_codes_fold_into_one_row(self):
        journal = [
            journal_event("waiting", T + n, code=f"hostile-{n}", reason="kept") for n in range(5)
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        check_shape(self, doc)
        self.assertEqual(len(doc["events"]), 1)
        event = doc["events"][0]
        self.assertEqual(event["kind"], "wait")
        self.assertEqual(event["text"], "wait")
        self.assertEqual(event["count"], 5)
        self.assertEqual(event["first_at"], T)
        self.assertEqual(event["at"], T + 4)

    def test_release_and_restart_rows_keep_their_own_shape(self):
        journal = [
            journal_event("release", T1, agent="worker-1"),
            journal_event("restart", T2, agent="worker-1"),
            dict(journal_event("worker-resume", T3, agent="worker-1"), outcome="timed-out"),
            journal_event("give_up", T4, agent="worker-1"),
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        texts = [(event["kind"], event["text"]) for event in doc["events"]]
        self.assertEqual(
            texts,
            [
                ("release", "claim released"),
                ("restart", "worker restarted"),
                ("resume", "worker resumed after timed-out"),
                ("give-up", "gave up, claim released"),
            ],
        )

    def test_undated_and_misshapen_rows_drop_out(self):
        journal = [
            journal_event("skip", T1, code="cap", reason="kept"),
            {"event": "skip", "at": None, "ticket": "acme/app#7", "code": "cap"},
            {"event": "skip", "at": "not a time", "ticket": "acme/app#7", "code": "cap"},
            "not a dict",
            None,
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        self.assertEqual(len(doc["events"]), 1)

    def test_identical_reviews_keep_their_own_rows(self):
        first = record("reviewer-a", "block", T4, ["normal"])
        second = record("reviewer-a", "block", T4, ["normal"])
        doc = timeline.build_timeline(bundle(records=[first, second]), NOW)
        reviews = [event for event in doc["events"] if event["kind"] == "review"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0]["text"], reviews[1]["text"])
        self.assertEqual(reviews[0]["count"], 1)
        self.assertEqual(reviews[1]["count"], 1)


class MissingJournal(unittest.TestCase):
    def test_steps_come_from_the_other_sources(self):
        agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
        doc = timeline.build_timeline(
            bundle(
                claim_at=T1,
                claim_agent="worker-1",
                journal=[],
                agents=agents,
                pull=None,
            ),
            NOW,
        )
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["taken"]["state"], "done")
        self.assertEqual(steps["worker"]["state"], "done")
        self.assertEqual(steps["pull"]["state"], "unknown")
        self.assertEqual(doc["events"], [])
        self.assertFalse(doc["truncated"])

    def test_a_missing_journal_is_an_empty_journal(self):
        doc = timeline.build_timeline(bundle(journal=None), NOW)
        self.assertEqual(doc["events"], [])
        self.assertEqual(main_steps(doc)["ready"]["state"], "next")


class SizeBound(unittest.TestCase):
    def rows(self, count):
        return [
            journal_event("skip", T + n, code="cap", reason="acme/app#7: cap, skipped")
            for n in range(count)
        ]

    def test_five_thousand_repeats_stay_small(self):
        doc = timeline.build_timeline(bundle(journal=self.rows(5000)), NOW)
        self.assertEqual(len(doc["events"]), 1)
        self.assertFalse(doc["truncated"])
        self.assertLessEqual(len(json.dumps(doc).encode("utf-8")), 6144)

    def test_many_distinct_events_cap_at_forty(self):
        # Unknown wait codes fold to one "wait" row, so distinctness
        # comes from unlisted event names, which never fold together.
        journal = [
            {"event": f"pass-{n % 100}", "at": T + n, "ticket": "acme/app#7"} for n in range(5000)
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        self.assertEqual(len(doc["events"]), timeline.MAX_EVENTS)
        self.assertTrue(doc["truncated"])
        self.assertLessEqual(len(json.dumps(doc).encode("utf-8")), 10240)

    def test_long_strings_are_capped(self):
        ticket = dict(bundle()["ticket"], title="t" * 500)
        journal = [journal_event("skip", T1, code="cap", reason="r" * 500)]
        doc = timeline.build_timeline(bundle(ticket=ticket, journal=journal), NOW)
        self.assertLessEqual(len(doc["title"]), timeline.TITLE_MAX)
        self.assertLessEqual(len(doc["events"][0]["text"]), timeline.DETAIL_MAX)

    def test_long_details_cut_at_a_word_boundary_with_an_ellipsis(self):
        full = "word " * 60
        ticket = dict(bundle()["ticket"], state="closed", updated_at=T2, closed_reason=full)
        doc = timeline.build_timeline(bundle(ticket=ticket), NOW)
        check_shape(self, doc)
        detail = main_steps(doc)["closed"]["detail"]
        self.assertTrue(detail.endswith(timeline.ELLIPSIS))
        self.assertLessEqual(len(detail), timeline.DETAIL_MAX)
        cut = len(detail) - len(timeline.ELLIPSIS)
        self.assertTrue(full.startswith(detail[:cut]))
        self.assertEqual(full[cut], " ")

    def test_spaceless_strings_cut_hard_with_an_ellipsis(self):
        ticket = dict(bundle()["ticket"], title="t" * 500)
        doc = timeline.build_timeline(bundle(ticket=ticket), NOW)
        self.assertEqual(
            doc["title"],
            "t" * (timeline.TITLE_MAX - len(timeline.ELLIPSIS)) + timeline.ELLIPSIS,
        )


class PrivacyScan(unittest.TestCase):
    def test_no_raw_identifier_reaches_the_wire(self):
        worker_id = "worker-9f31ac"
        reviewer_id = "reviewer-77bd02"
        # Built at runtime, never as a literal: the staged scan
        # refuses home-path literals even in fixtures.
        hostile_home = os.sep + "home" + os.sep + "alice"
        hostile_path = hostile_home + os.sep + "work" + os.sep + "out.log"
        unit_name = "demo-" + "9f31ac" + ".service"
        journal = [
            journal_event(
                "start",
                T1,
                kind="start",
                reason="started " + unit_name,
            ),
            journal_event(
                "skip",
                T1 + 1.0,
                code="cap",
                reason=f"acme/app#7: cap, {worker_id} waiting at {hostile_path}",
            ),
            journal_event(
                "waiting",
                T1 + 2.0,
                reason="stuck on host-2 for " + reviewer_id,
            ),
            journal_event("release", T2, agent=reviewer_id),
        ]
        agents = [
            dict(agent(worker_id, "worker", T1), host="host-2", transcript="/x"),
            dict(agent(reviewer_id, "reviewer", T2), host="host-2"),
        ]
        records = [
            dict(
                record(reviewer_id, "block", T4, ["normal"]),
                author=worker_id,
                session=hostile_home + "/.local/share/sessions/x",
            )
        ]
        ticket = dict(
            bundle()["ticket"],
            title="Fix it\x00\nmultiline",
            state="open",
        )
        doc = timeline.build_timeline(
            bundle(
                ticket=ticket,
                claim_at=T1,
                claim_agent=worker_id,
                journal=journal,
                agents=agents,
                records=records,
                pull={"number": 12, "state": "open"},
            ),
            NOW,
        )
        check_shape(self, doc)
        payload = json.dumps(doc)
        for secret in (
            worker_id,
            reviewer_id,
            unit_name,
            "host-2",
            hostile_home,
            hostile_home + "/",
            hostile_path,
            ".local/share",
            "alice",
            "out.log",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, payload)
        self.assertIn("worker 1", payload)
        self.assertIn("reviewer r1", payload)
        texts = [(event["kind"], event["text"]) for event in doc["events"]]
        self.assertEqual(
            texts,
            [
                ("start", "started"),
                ("wait", "wait: cap"),
                ("wait", "wait"),
                ("release", "claim released"),
                ("review", "block by reviewer r1, 1 finding"),
            ],
        )
        steps = main_steps(doc)
        self.assertEqual(steps["taken"]["detail"], "claimed by worker 1")
        self.assertIn("reviewer r1", steps["review"]["detail"])

    def test_hostile_structured_fields_read_as_bare_shapes(self):
        # Built at runtime, never as literals: the staged scan
        # refuses home-path literals even in fixtures.
        hostile_home = os.sep + "home" + os.sep + "carol"
        hostile_path = hostile_home + os.sep + "work" + os.sep + "unit.log"
        hostile_skip = "waiting at " + hostile_path
        hostile_wait = "stuck at " + hostile_path
        hostile_kind = "starting " + hostile_path
        hostile_cause = "worktree " + hostile_path + " dirty"
        hostile_outcome = "failed at " + hostile_path
        journal = [
            journal_event("skip", T1, code=hostile_skip, reason="kept"),
            journal_event("waiting", T1 + 1.0, code=hostile_wait, reason="kept"),
            journal_event("start", T1 + 2.0, kind=hostile_kind, reason="kept"),
            journal_event("release", T2, agent="worker-1", cause=hostile_cause),
            journal_event("worker-resume", T3, agent="worker-1", outcome=hostile_outcome),
        ]
        doc = timeline.build_timeline(bundle(journal=journal), NOW)
        check_shape(self, doc)
        payload = json.dumps(doc)
        for secret in (
            hostile_skip,
            hostile_wait,
            hostile_kind,
            hostile_cause,
            hostile_outcome,
            hostile_path,
            hostile_home,
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, payload)
        texts = [(event["kind"], event["text"]) for event in doc["events"]]
        # Both hostile codes read as the same bare "wait", so the skip
        # and waiting rows fold into one row with a count of two.
        self.assertEqual(
            texts,
            [
                ("wait", "wait"),
                ("start", "started"),
                ("release", "claim released"),
                ("resume", "worker resumed"),
            ],
        )
        self.assertEqual(doc["events"][0]["count"], 2)
        self.assertEqual(main_steps(doc)["ready"]["detail"], "waiting")


class JournalTokenAllowlists(unittest.TestCase):
    def test_allowlist_tokens_match_their_owners(self):
        from korapy import drive

        self.assertEqual(timeline.RESUME_OUTCOMES, drive.WORKER_FAILURE_OUTCOMES)
        self.assertEqual(timeline.START_KINDS, timeline.admission.FRESH_KINDS + drive.SUMMARY_KINDS)

    def test_release_causes_render_their_cause(self):
        # RELEASE_CAUSES has no owner constant to pin against (unlike
        # RESUME_OUTCOMES/START_KINDS), so the expected vocabulary is
        # spelled out here: one cause per drive release site. A typo in
        # the literal reads fail-closed as the bare shape, so each
        # cause must render its "(cause)" text or this fails.
        expected = ("research", "orphan", "reviewed", "stuck", "takeover", "worker-failed")
        self.assertEqual(set(timeline.RELEASE_CAUSES), set(expected))
        for cause in expected:
            with self.subTest(cause=cause):
                journal = [journal_event("release", T1, agent="worker-1", cause=cause)]
                doc = timeline.build_timeline(bundle(journal=journal), NOW)
                check_shape(self, doc)
                self.assertEqual(doc["events"][0]["text"], f"claim released ({cause})")


class BadBundles(unittest.TestCase):
    def test_malformed_bundles_raise(self):
        for bad in (
            None,
            {},
            {"ticket": None},
            {"ticket": {"repo": "app", "number": 0}},
            {"ticket": {"repo": "app", "number": -2}},
            {"ticket": {"repo": "app", "number": True}},
            {"ticket": {"repo": "app", "number": "7"}},
            bundle(fix_threshold="bogus"),
        ):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, timeline.build_timeline, bad, NOW)

    def test_malformed_rows_degrade_quietly(self):
        doc = timeline.build_timeline(
            bundle(
                journal=[None, 42, {"event": "skip"}],
                agents=[None, {"agent": "w", "role": "worker"}],
                records=[None, {"verdict": "block"}],
                resume_max="many",
                resume_backoff_s="soon",
                checks={"state": "bogus", "pending": "many"},
            ),
            NOW,
        )
        check_shape(self, doc)


#: Stamps no calendar can date: non-finite, and finite but huge.
UNDATABLE = (float("nan"), float("inf"), float("-inf"), 1e300, -1e300)


class NonFiniteStamps(unittest.TestCase):
    def test_stamp_dates_skips_non_finite_times(self):
        rows = [
            {"key": "taken", "at": float("inf")},
            {"key": "worker", "at": float("nan")},
            {"key": "filed", "at": T},
        ]
        timeline._stamp_dates(rows)
        for row in rows:
            self.assertNotIn("date", row)

    def test_epoch_reads_undatable_stamps_as_unknown(self):
        for value in (*UNDATABLE, 10**400, "", "9999-12-31T23:59:59-23:00", True, None):
            with self.subTest(value=value):
                self.assertIsNone(timeline._epoch(value))
        self.assertEqual(timeline._epoch(T), T)
        self.assertEqual(timeline._epoch(0), 0.0)

    def test_every_time_on_the_wire_is_finite(self):
        for bad in UNDATABLE:
            base = bundle()
            doc = timeline.build_timeline(
                bundle(
                    ticket=dict(base["ticket"], state="closed", created_at=bad, updated_at=bad),
                    claim_at=bad,
                    claim_agent="worker-1",
                    journal=[
                        journal_event("skip", bad, code="hold"),
                        journal_event("start", bad, kind="start"),
                        journal_event("start", T1, kind="start"),
                        journal_event("release", bad, cause="stuck"),
                    ],
                    agents=[agent("worker-1", "worker", bad, bad, "failed")],
                    records=[
                        record("rev-1", "block", bad, ("high",)),
                        record("rev-2", "approve", bad),
                    ],
                    pull={"number": 9, "state": "merged", "opened_at": bad, "merged_at": bad},
                    checks={"state": "pending", "pending": 1},
                ),
                NOW,
            )
            with self.subTest(bad=bad):
                check_shape(self, doc)
                json.dumps(doc, allow_nan=False)
                self.assertEqual([row["at"] for row in doc["events"]], [T1, None, None])

    def test_an_undatable_end_still_reads_as_ended(self):
        for bad in UNDATABLE:
            doc = timeline.build_timeline(
                bundle(agents=[agent("worker-1", "worker", T1, bad, "ok")]), NOW
            )
            with self.subTest(bad=bad):
                worker = main_steps(doc)["worker"]
                self.assertEqual((worker["state"], worker["at"]), ("done", T1))
                self.assertNotIn("until", worker)

    def test_build_timeline_with_non_finite_claim_never_crashes(self):
        doc = timeline.build_timeline(
            bundle(
                claim_at=float("inf"),
                claim_agent="worker-1",
                journal=[journal_event("start", float("inf"), kind="start")],
                agents=[agent("worker-1", "worker", float("inf"))],
            ),
            NOW,
        )
        for row in doc["steps"]:
            self.assertNotIn("date", row)
        for event in doc["events"]:
            self.assertNotIn("date", event)


def assembled_bundle(**over):
    """An assembled bundle over fakes; override any seam."""
    params = {
        "resolve": lambda repo: ("app", "acme/app"),
        "store": lambda tracker_repo, number: {
            "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
            "pulls": [],
            "claim": None,
        },
        "journal": lambda tracker_repo, number: [],
        "registry": lambda short_repo, tracker_repo, number: [],
        "records": lambda short_repo, number: [],
        "tracker": lambda tracker_repo, number: None,
        "pulls": lambda tracker_repo, number, stored: None,
        "forge": lambda tracker_repo, number: None,
        "limits": lambda short_repo: {
            "resume_max": 3,
            "resume_backoff_s": 600.0,
            "fix_threshold": "normal",
        },
    }
    params.update(over)
    return timeline.assemble_bundle("app", 7, now=NOW, **params)


class AssembleBundle(unittest.TestCase):
    def test_full_bundle_builds(self):
        doc = timeline.build_timeline(assembled_bundle(), NOW)
        check_shape(self, doc)

    def test_repo_unknown_propagates(self):
        def resolve(repo):
            raise timeline.RepoUnknown("nope")

        self.assertRaises(timeline.RepoUnknown, assembled_bundle, **{"resolve": resolve})

    def test_ticket_unknown_when_no_source_knows_it(self):
        self.assertRaises(
            timeline.TicketUnknown,
            assembled_bundle,
            **{
                "store": lambda tracker_repo, number: {
                    "issue": None,
                    "pulls": [],
                    "claim": None,
                }
            },
        )

    def test_board_hit_covers_a_tracker_outage(self):
        doc = timeline.build_timeline(assembled_bundle(tracker=lambda *args: None), NOW)
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "unknown")

    def test_seam_failure_propagates_to_the_route(self):
        def tracker(tracker_repo, number):
            raise RuntimeError("github down")

        params = {
            "store": lambda tracker_repo, number: {
                "issue": None,
                "pulls": [],
                "claim": None,
            },
            "tracker": tracker,
        }
        self.assertRaises(RuntimeError, assembled_bundle, **params)

    def test_created_time_is_cached_forever(self):
        calls = []

        def tracker(tracker_repo, number):
            calls.append((tracker_repo, number))
            return {"title": "Fix the thing", "state": "open", "created_at": T}

        def miss(tracker_repo, number):
            return {"issue": None, "pulls": [], "claim": None}

        created = {}
        first = assembled_bundle(tracker=tracker, created_cache=created, store=miss)
        self.assertEqual(calls, [("acme/app", 7)])
        self.assertEqual(created, {("acme/app", 7): T})
        self.assertEqual(first["ticket"]["created_at"], T)

        def boom(tracker_repo, number):
            raise AssertionError("tracker read twice")

        second = assembled_bundle(
            tracker=boom,
            created_cache=created,
            store=miss,
            journal=lambda tracker_repo, number: [
                journal_event("start", T1, kind="start", reason="started")
            ],
        )
        self.assertEqual(second["ticket"]["created_at"], T)
        doc = timeline.build_timeline(second, NOW)
        self.assertEqual(main_steps(doc)["filed"]["state"], "done")

    def test_stored_open_pull_needs_no_tracker_listing(self):
        seen = []

        def store(tracker_repo, number):
            return {
                "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
                "pulls": [{"number": 12, "state": "open", "updated_at": T3}],
                "claim": None,
            }

        def pulls(tracker_repo, number, stored):
            seen.append(stored)
            return {"number": 12, "state": "open", "merged_at": None}

        forged = {
            "state": "open",
            "head_sha": "abc123",
            "opened_at": T3,
            "checks_state": "passing",
            "checks_pending": 0,
        }
        found = assembled_bundle(
            store=store, pulls=pulls, forge=lambda tracker_repo, number: forged
        )
        self.assertEqual(
            found["pull"],
            {
                "number": 12,
                "state": "open",
                "merged_at": None,
                "opened_at": T3,
                "head_sha": "abc123",
            },
        )
        self.assertEqual(found["checks"], {"state": "passing", "pending": 0})
        self.assertEqual(seen, [[{"number": 12, "state": "open", "updated_at": T3}]])

    def test_second_poll_reuses_the_cached_rollup(self):
        calls = []
        forged = {
            "state": "open",
            "head_sha": "abc123",
            "opened_at": T3,
            "checks_state": "pending",
            "checks_pending": 1,
        }

        def forge(tracker_repo, number):
            calls.append((tracker_repo, number))
            return dict(forged)

        params = {
            "pulls": lambda tracker_repo, number, stored: {
                "number": 12,
                "state": "open",
                "merged_at": None,
            },
            "forge": forge,
            "checks_cache": {},
        }
        first = assembled_bundle(**params)
        second = assembled_bundle(**params)
        self.assertEqual(calls, [("acme/app", 12)])
        self.assertEqual(first["checks"], {"state": "pending", "pending": 1})
        self.assertEqual(second["checks"], {"state": "pending", "pending": 1})

    def test_stale_cache_covers_a_forge_outage(self):
        stale = {("acme/app", 12): ("abc123", T3, "passing", 0, NOW - 600.0)}
        params = {
            "pulls": lambda tracker_repo, number, stored: {
                "number": 12,
                "state": "open",
                "merged_at": None,
            },
            "forge": lambda tracker_repo, number: (_ for _ in ()).throw(
                RuntimeError("github down")
            ),
            "checks_cache": stale,
        }
        found = assembled_bundle(**params)
        self.assertEqual(found["checks"], {"state": "passing", "pending": 0})
        self.assertEqual(found["pull"]["head_sha"], "abc123")

    def test_pull_index_fallback_names_the_merged_pull(self):
        def pulls(tracker_repo, number, stored):
            return {"number": 9, "state": "merged", "merged_at": T6}

        found = assembled_bundle(pulls=pulls, forge=lambda tracker_repo, number: None)
        self.assertEqual(found["pull"]["state"], "merged")
        self.assertEqual(found["pull"]["merged_at"], T6)
        self.assertIsNone(found["checks"])
        doc = timeline.build_timeline(found, NOW)
        steps = main_steps(doc)
        self.assertEqual(steps["merged"]["state"], "done")
        self.assertEqual(steps["merged"]["at"], T6)
        self.assertEqual(steps["checks"]["state"], "unknown")

    def test_running_worker_under_the_short_spelling_is_found(self):
        seen = []

        def registry(short_repo, tracker_repo, number):
            seen.append((short_repo, tracker_repo, number))
            return [agent("worker-1", "worker", T1)]

        found = assembled_bundle(registry=registry)
        self.assertEqual(seen, [("app", "acme/app", 7)])
        doc = timeline.build_timeline(found, NOW)
        check_shape(self, doc)
        self.assertEqual(main_steps(doc)["worker"]["state"], "now")
        self.assertEqual(main_steps(doc)["worker"]["detail"], "worker 1 running")

    def test_claim_time_survives_a_released_claim(self):
        journal = [journal_event("start", T1, kind="start", reason="started")]

        def store(tracker_repo, number):
            return {
                "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
                "pulls": [],
                "claim": None,
            }

        found = assembled_bundle(store=store, journal=lambda *args: journal)
        self.assertIsNone(found["claim_at"])
        doc = timeline.build_timeline(found, NOW)
        self.assertEqual(main_steps(doc)["taken"]["state"], "done")
        self.assertEqual(main_steps(doc)["taken"]["at"], T1)


class FakeTimeline:
    """An injected bundle reader: canned bundle, recorded calls."""

    def __init__(self, make_bundle=None, error=None):
        self.make_bundle = make_bundle or (lambda repo, number: bundle())
        self.error = error
        self.calls = []

    def __call__(self, repo, number):
        self.calls.append((repo, number))
        if self.error is not None:
            raise self.error
        result = self.make_bundle(repo, number)
        if isinstance(result, dict):
            return dict(result)
        return result


class TimelineRoute(ServeCase):
    def start(self, reader, **kwargs):
        kwargs.setdefault("timeline_fn", reader)
        return self.start_server(FakeBuilder(healthy_doc()), **kwargs)

    def get_json(self, server, target):
        status, headers, body = self.fetch(server, "GET", target)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        return status, json.loads(body)

    def test_timeline_answers_the_built_document(self):
        reader = FakeTimeline()
        server, _ = self.start(reader)
        status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 200)
        check_shape(self, doc, now=SERVER_NOW)
        self.assertEqual(reader.calls, [("app", 7)])

    def test_timeline_needs_repo_and_a_valid_number(self):
        reader = FakeTimeline()
        server, _ = self.start(reader)
        for target in (
            "/v1/timeline?repo=app",
            "/v1/timeline?number=7",
            "/v1/timeline?repo=app&number=seven",
            "/v1/timeline?repo=app&number=",
            "/v1/timeline?repo=app&number=0",
            "/v1/timeline?repo=app&number=-3",
        ):
            with self.subTest(target=target):
                status, doc = self.get_json(server, target)
                self.assertEqual(status, 400, target)
                self.assertIn("error", doc)
        self.assertEqual(reader.calls, [])

    def test_unknown_repo_is_404_unknown_repo(self):
        server, _ = self.start(FakeTimeline(error=timeline.RepoUnknown("nope")))
        status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 404)
        self.assertEqual(doc, {"error": "unknown repo"})

    def test_unknown_ticket_is_404_unknown_ticket(self):
        server, _ = self.start(FakeTimeline(error=timeline.TicketUnknown("nope")))
        status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 404)
        self.assertEqual(doc, {"error": "unknown ticket"})

    def test_settings_and_launch_failures_are_500_with_the_cause_on_stderr(self):
        for error in (
            launch.LaunchError("no session"),
            settings.SettingsError("unknown repo 'nosuch'"),
        ):
            with self.subTest(error=error):
                server, _ = self.start(FakeTimeline(error=error))
                err = io.StringIO()
                with redirect_stderr(err):
                    status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
                self.assertEqual(status, 500, error)
                self.assertEqual(doc, {"error": "timeline unavailable"})
                self.assertIn("korapy serve:", err.getvalue())
                self.assertIn(str(error), err.getvalue())

    def test_failed_read_is_a_generic_500(self):
        server, _ = self.start(FakeTimeline(error=RuntimeError("gone")))
        status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 500)
        self.assertEqual(doc, {"error": "timeline unavailable"})

    def test_junk_bundle_is_a_generic_500(self):
        server, _ = self.start(FakeTimeline(make_bundle=lambda repo, number: {"nope": 1}))
        status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 500)
        self.assertEqual(doc, {"error": "timeline unavailable"})

    def test_route_serves_the_live_default_reader(self):
        seen = []

        def reader(repo, number):
            seen.append((repo, number))
            return bundle()

        state_reader = FakeBuilder(healthy_doc())
        server = self.start_server(state_reader, timeline_fn=reader)[0]
        status, doc = self.get_json(server, "/v1/timeline?repo=demo&number=3")
        self.assertEqual(status, 200)
        check_shape(self, doc, now=SERVER_NOW)
        self.assertEqual(doc["ref"], "app#7")
        self.assertEqual(seen, [("demo", 3)])
        self.assertEqual(server.state.timeline_fn, reader)
        self.assertEqual(server.state.timeline_created, {})
        self.assertEqual(server.state.timeline_checks, {})

    def test_default_reader_shares_the_server_caches(self):
        server = self.start_server(FakeBuilder(healthy_doc()))[0]
        self.assertEqual(server.state.timeline_created, {})
        self.assertEqual(server.state.timeline_checks, {})
        self.assertEqual(server.state.timeline_pulls, {})
        with mock.patch.object(
            timeline, "assemble_bundle", side_effect=timeline.RepoUnknown("nope")
        ) as assemble:
            status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
            self.assertEqual(status, 404)
            self.assertEqual(doc, {"error": "unknown repo"})
        assemble.assert_called_once()
        _, kwargs = assemble.call_args
        self.assertIs(kwargs["created_cache"], server.state.timeline_created)
        self.assertIs(kwargs["checks_cache"], server.state.timeline_checks)
        self.assertIs(kwargs["pulls_cache"], server.state.timeline_pulls)
        self.assertFalse(kwargs["wait_for_forge"])


class FakeTrackerItem:
    """A tracker item double with the fields the assembly reads."""

    def __init__(self, title="Fix the thing", state="open", created_at=T):
        self.title = title
        self.state = state
        self.created_at = created_at


class FakeTracker:
    """A tracker double: canned items, recorded calls."""

    def __init__(self, items=(), error=None):
        self.items = dict(items)
        self.error = error
        self.calls = []

    def item(self, repo, number):
        self.calls.append((repo, number))
        if self.error is not None:
            raise self.error
        try:
            return self.items[(repo, number)]
        except KeyError:
            from korapy import tracker as tracker_iface

            raise tracker_iface.TrackerError("repos/acme/app/issues/7 (HTTP 404)") from None

    def pulls_index(self, repo, max_calls, *, merged_since=None):
        raise AssertionError("unfaked pulls_index")


class QuietTracker(FakeTracker):
    """A tracker double with a benign empty pulls index (no network)."""

    def pulls_index(self, repo, max_calls, *, merged_since=None):
        return SimpleNamespace(by_issue={}, complete=True)


class TimelineFromBareCwd(ServeCase):
    """The installed service's startup shape: no ops-root working directory.

    The service unit starts outside any checkout, so the old
    checkout-relative resolution answered 404 for every repo. With
    the owner resolving through the registered projects, a listed
    ticket answers 200 with all twelve steps from a bare cwd: the
    production resolve and limits readers run for real (only the
    network seams stay faked), driving `timeline_bundle` through
    `assemble_bundle` and `build_timeline`.
    """

    def get_json(self, server, target):
        status, headers, body = self.fetch(server, "GET", target)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        return status, json.loads(body)

    def test_listed_ticket_answers_200_with_twelve_steps(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
            tracker = QuietTracker({("acme/app", 7): FakeTrackerItem()})
            with (
                tempfile.TemporaryDirectory(prefix="korapy-timeline-bare-") as bare,
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(
                    timeline.trackers,
                    "production_forge",
                    side_effect=RuntimeError("no forge in this test"),
                ),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                old = os.getcwd()
                os.chdir(bare)
                try:
                    status, headers, body = self.fetch(
                        server, "GET", "/v1/timeline?repo=app&number=7"
                    )
                    server.state.join_timeline_threads(timeout=10)
                finally:
                    os.chdir(old)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        doc = json.loads(body)
        self.assertEqual(doc["ref"], "app#7")
        self.assertEqual([step["key"] for step in doc["steps"]], list(timeline.STEPS))
        self.assertEqual(doc["steps"][0]["state"], "done")
        self.assertIn(("acme/app", 7), tracker.calls)

    def test_two_projects_answer_200_with_twelve_steps_from_a_bare_cwd(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-a-") as ops_a:
            clone_a = os.path.join(ops_a, "clone")
            os.makedirs(os.path.join(clone_a, ".git"))
            with open(os.path.join(ops_a, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-b-") as ops_b:
                clone_b = os.path.join(ops_b, "clone")
                os.makedirs(os.path.join(clone_b, ".git"))
                with open(os.path.join(ops_b, "korapy.toml"), "w", encoding="utf-8") as handle:
                    handle.write('[[repo]]\nname = "korapy"\nclone = { path = "clone" }\n')
                owned = [
                    projects.Project(name="demo", unit_prefix="demo", root=ops_a),
                    projects.Project(name="other", unit_prefix="other", root=ops_b),
                ]
                tracker = QuietTracker(
                    {
                        ("acme/app", 7): FakeTrackerItem(),
                        ("acme/other", 7): FakeTrackerItem(),
                    }
                )
                with (
                    tempfile.TemporaryDirectory(prefix="korapy-timeline-bare-") as bare,
                    mock.patch.object(timeline.projects, "load_all", return_value=owned),
                    mock.patch.object(
                        timeline.repomaps,
                        "production_repo_maps",
                        return_value={
                            "demo": {"app": "acme/app"},
                            "other": {"korapy": "acme/other"},
                        },
                    ),
                    mock.patch.object(
                        timeline.trackers, "production_tracker", return_value=tracker
                    ),
                    mock.patch.object(
                        timeline.trackers,
                        "production_forge",
                        side_effect=RuntimeError("no forge in this test"),
                    ),
                ):
                    server, _ = self.start_server(FakeBuilder(healthy_doc()))
                    old = os.getcwd()
                    os.chdir(bare)
                    try:
                        short_status, _, short_body = self.fetch(
                            server, "GET", "/v1/timeline?repo=app&number=7"
                        )
                        tracker_status, _, tracker_body = self.fetch(
                            server, "GET", "/v1/timeline?repo=acme/other&number=7"
                        )
                        server.state.join_timeline_threads(timeout=10)
                    finally:
                        os.chdir(old)
        self.assertEqual(short_status, 200)
        short_doc = json.loads(short_body)
        self.assertEqual(short_doc["ref"], "app#7")
        self.assertEqual([step["key"] for step in short_doc["steps"]], list(timeline.STEPS))
        self.assertEqual(len(short_doc["steps"]), 12)
        self.assertEqual(tracker_status, 200)
        tracker_doc = json.loads(tracker_body)
        self.assertEqual(tracker_doc["ref"], "korapy#7")
        self.assertEqual([step["key"] for step in tracker_doc["steps"]], list(timeline.STEPS))
        self.assertEqual(len(tracker_doc["steps"]), 12)
        self.assertIn(("acme/app", 7), tracker.calls)
        self.assertIn(("acme/other", 7), tracker.calls)

    def test_unlisted_repo_stays_404_from_a_bare_cwd(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-bare-") as bare:
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=[]),
                mock.patch.object(
                    timeline.trackers,
                    "production_tracker",
                    side_effect=AssertionError("no tracker read"),
                ),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                old = os.getcwd()
                os.chdir(bare)
                try:
                    status, doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
                finally:
                    os.chdir(old)
        self.assertEqual(status, 404)
        self.assertEqual(doc, {"error": "unknown repo"})


class ProductionRouteResolve(unittest.TestCase):
    def registered(self, *entries):
        return [projects.Project(name=name, unit_prefix=name, root=root) for name, root in entries]

    def test_unknown_repo_is_repo_unknown(self):
        with (
            mock.patch.object(timeline.projects, "load_all", return_value=[]),
            mock.patch.object(timeline.settings, "find_root", return_value=None),
            mock.patch.object(
                timeline.launch, "target", side_effect=AssertionError("no target read")
            ),
        ):
            self.assertRaises(timeline.RepoUnknown, timeline.resolve_route_repo, "app")

    def test_known_repo_validates_once_in_the_owning_root(self):
        owned = self.registered(("demo", "/ops/demo"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt) as target,
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={"demo": {"app": "acme/app"}},
            ),
        ):
            self.assertEqual(timeline.resolve_route_repo("app"), ("/ops/demo", "app", "acme/app"))
        target.assert_called_once_with("/ops/demo", "app")

    def test_spelling_comes_from_the_owning_project_map_only(self):
        owned = self.registered(("demo", "/ops/demo"), ("other", "/ops/other"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt),
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={
                    "demo": {"app": "acme/app"},
                    "other": {"web": "acme/web"},
                },
            ),
        ):
            self.assertEqual(timeline.resolve_route_repo("app"), ("/ops/demo", "app", "acme/app"))

    def test_duplicate_short_names_are_unknown(self):
        owned = self.registered(("demo", "/ops/demo"), ("other", "/ops/other"))
        with (
            mock.patch.object(
                timeline.launch, "target", side_effect=AssertionError("no target read")
            ) as target,
            mock.patch.object(timeline.settings, "find_root", return_value=None),
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={
                    "demo": {"app": "acme/app"},
                    "other": {"app": "acme/other-app"},
                },
            ),
        ):
            self.assertRaises(timeline.RepoUnknown, timeline.resolve_route_repo, "app")
        target.assert_not_called()

    def test_tracker_spelling_resolves_to_the_short_entry(self):
        owned = self.registered(("demo", "/ops/demo"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt) as target,
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={"demo": {"app": "acme/app"}},
            ),
        ):
            self.assertEqual(
                timeline.resolve_route_repo("acme/app"), ("/ops/demo", "app", "acme/app")
            )
        target.assert_called_once_with("/ops/demo", "app")

    def test_agreeing_duplicate_shorts_resolve(self):
        owned = self.registered(("demo", "/ops/demo"), ("other", "/ops/other"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt) as target,
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={
                    "demo": {"app": "acme/app"},
                    "other": {"app": "acme/app"},
                },
            ),
        ):
            self.assertEqual(timeline.resolve_route_repo("app"), ("/ops/demo", "app", "acme/app"))
        target.assert_called_once_with("/ops/demo", "app")

    def test_shared_tracker_spelling_resolves_to_first_project(self):
        owned = self.registered(("demo", "/ops/demo"), ("other", "/ops/other"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt) as target,
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={
                    "demo": {"app": "acme/app"},
                    "other": {"app": "acme/app"},
                },
            ),
        ):
            self.assertEqual(
                timeline.resolve_route_repo("acme/app"), ("/ops/demo", "app", "acme/app")
            )
        target.assert_called_once_with("/ops/demo", "app")

    def test_shared_tracker_from_different_shorts_resolves_to_first_project_short(self):
        owned = self.registered(("demo", "/ops/demo"), ("other", "/ops/other"))
        with (
            mock.patch.object(timeline.launch, "target", return_value=mock.sentinel.tgt) as target,
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={
                    "demo": {"app": "acme/app"},
                    "other": {"korapy": "acme/app"},
                },
            ),
        ):
            self.assertEqual(
                timeline.resolve_route_repo("acme/app"), ("/ops/demo", "app", "acme/app")
            )
        target.assert_called_once_with("/ops/demo", "app")

    def test_broken_registry_propagates(self):
        with (
            mock.patch.object(
                timeline.projects,
                "load_all",
                side_effect=projects.ProjectsError("bad registration"),
            ),
            mock.patch.object(
                timeline.launch, "target", side_effect=AssertionError("no target read")
            ),
        ):
            self.assertRaises(projects.ProjectsError, timeline.resolve_route_repo, "app")

    def test_broken_maps_propagate(self):
        owned = self.registered(("demo", "/ops/demo"))
        with (
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                side_effect=settings.SettingsError("bad toml"),
            ),
            mock.patch.object(
                timeline.launch, "target", side_effect=AssertionError("no target read")
            ),
        ):
            self.assertRaises(settings.SettingsError, timeline.resolve_route_repo, "app")

    def test_broken_clone_propagates_instead_of_reading_unknown(self):
        owned = self.registered(("demo", "/ops/demo"))
        with (
            mock.patch.object(
                timeline.launch,
                "target",
                side_effect=launch.LaunchError("not a git clone"),
            ),
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={"demo": {"app": "acme/app"}},
            ),
        ):
            self.assertRaises(launch.LaunchError, timeline.resolve_route_repo, "app")

    def test_repo_resolves_through_the_registered_project_outside_any_checkout(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = self.registered(("demo", ops))
            with (
                tempfile.TemporaryDirectory(prefix="korapy-timeline-bare-") as bare,
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
            ):
                old = os.getcwd()
                os.chdir(bare)
                try:
                    found = timeline.resolve_route_repo("app")
                finally:
                    os.chdir(old)
        self.assertEqual(found, (ops, "app", "acme/app"))

    def test_unknown_spelling_falls_back_to_the_checkout(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "local"\nclone = { path = "clone" }\n')
            with mock.patch.object(timeline.projects, "load_all", return_value=[]):
                old = os.getcwd()
                os.chdir(ops)
                try:
                    found = timeline.resolve_route_repo("local")
                finally:
                    os.chdir(old)
        self.assertEqual(found, (ops, "local", "local"))

    def test_unknown_repo_stays_unknown_outside_any_checkout(self):
        with (
            tempfile.TemporaryDirectory(prefix="korapy-timeline-bare-") as bare,
            mock.patch.object(timeline.projects, "load_all", return_value=[]),
        ):
            old = os.getcwd()
            os.chdir(bare)
            try:
                self.assertRaises(timeline.RepoUnknown, timeline.resolve_route_repo, "app")
            finally:
                os.chdir(old)


class ProductionStore(unittest.TestCase):
    def item_row(self, **over):
        row = mock.Mock()
        row.kind = "issue"
        row.repo = "acme/app"
        row.number = 7
        row.title = "Fix the thing"
        row.body = ""
        row.state = "open"
        row.tracker_updated_at = T7
        row.fetched_at = T6
        for key, value in over.items():
            setattr(row, key, value)
        return row

    def claim(self):
        held = mock.Mock()
        held.agent = "worker-1"
        held.claimed_at = T1
        return held

    def test_issue_pull_and_claim_reads(self):
        pull_row = mock.Mock()
        pull_row.kind = "pr"
        pull_row.repo = "acme/app"
        pull_row.number = 12
        pull_row.title = "Fix the thing (#7)"
        pull_row.body = "Closes #7"
        pull_row.state = "open"
        pull_row.tracker_updated_at = T3
        store = mock.Mock()
        store.poll_snapshot.return_value = [self.item_row(), pull_row]
        store.claims_all.return_value = {("acme/app", 7): self.claim()}
        with (
            mock.patch.object(os.path, "exists", return_value=True),
            mock.patch.object(timeline.board, "open_store") as opener,
        ):
            opener.return_value.__enter__.return_value = store
            found = timeline.production_store("acme/app", 7)
        self.assertEqual(
            found["issue"],
            {"title": "Fix the thing", "state": "open", "updated_at": T7},
        )
        self.assertEqual(len(found["pulls"]), 1)
        self.assertEqual(found["pulls"][0]["number"], 12)
        self.assertEqual(found["claim"], {"agent": "worker-1", "claimed_at": T1})

    def test_missing_store_reads_all_none(self):
        with mock.patch.object(timeline.board, "db_path", return_value="/nonexistent.db"):
            with mock.patch.object(os.path, "exists", return_value=False):
                found = timeline.production_store("acme/app", 7)
        self.assertEqual(found, {"issue": None, "pulls": [], "claim": None})

    def test_broken_store_reads_all_none(self):
        with (
            mock.patch.object(os.path, "exists", return_value=True),
            mock.patch.object(timeline.board, "open_store", side_effect=OSError("gone")),
        ):
            found = timeline.production_store("acme/app", 7)
        self.assertEqual(found, {"issue": None, "pulls": [], "claim": None})


class ProductionJournal(unittest.TestCase):
    def write(self, directory, name, entries):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry) + "\n")
        return path

    def test_archives_read_before_live_and_filter_to_the_ticket(self):
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-") as tmp:
            live = os.path.join(tmp, "journal.jsonl")
            self.write(
                tmp,
                "journal-2024-01-01.jsonl",
                [journal_event("skip", T1, code="cap", reason="old", ticket="acme/app#7")],
            )
            self.write(
                tmp,
                "journal.jsonl",
                [
                    journal_event("start", T2, kind="start", ticket="acme/app#7"),
                    journal_event("start", T3, kind="start", ticket="acme/app#9"),
                ],
            )
            with mock.patch.object(timeline.drivestate, "journal_path", return_value=live):
                found = timeline.production_journal("acme/app", 7)
        self.assertEqual([entry["at"] for entry in found], [T1, T2])
        self.assertTrue(all(entry["ticket"] == "acme/app#7" for entry in found))

    def test_missing_journal_reads_empty(self):
        with mock.patch.object(
            timeline.drivestate, "journal_path", return_value="/nonexistent/journal.jsonl"
        ):
            self.assertEqual(timeline.production_journal("acme/app", 7), [])


class ProductionRegistry(unittest.TestCase):
    def test_only_the_ticket_entries_read(self):
        entries = [
            {
                "id": "worker-1",
                "ticket": {"repo": "app", "number": 7},
                "role": "worker",
                "started_at": T2,
                "ended_at": None,
                "outcome": None,
            },
            {
                "id": "worker-0",
                "ticket": {"repo": "acme/app", "number": 7},
                "role": "worker",
                "started_at": T1,
                "ended_at": T2,
                "outcome": "ok",
            },
            {
                "id": "other",
                "ticket": {"repo": "acme/app", "number": 9},
                "role": "worker",
                "started_at": T1,
                "ended_at": None,
                "outcome": None,
            },
            {
                "id": "foreign",
                "ticket": {"repo": "other/app", "number": 7},
                "role": "worker",
                "started_at": T1,
                "ended_at": None,
                "outcome": None,
            },
            {"id": "recordless", "ticket": None, "role": "worker"},
            "not a dict",
        ]
        with mock.patch.object(timeline.registry, "load_all", return_value=entries):
            found = timeline.production_registry("app", "acme/app", 7)
        self.assertEqual([entry["agent"] for entry in found], ["worker-0", "worker-1"])
        self.assertNotIn("ticket", found[0])
        self.assertNotIn("id", found[0])

    def test_broken_registry_reads_empty(self):
        with mock.patch.object(timeline.registry, "load_all", side_effect=OSError):
            self.assertEqual(timeline.production_registry("app", "acme/app", 7), [])


class ProductionRecords(unittest.TestCase):
    def test_findings_map_to_severities(self):
        payload = {
            "verdict": "block",
            "at": T4,
            "reviewer": "reviewer-1",
            "author": "worker-1",
            "session": os.sep + "session" + os.sep + "x",
            "findings": [{"severity": "high", "text": "x"}, "not a dict"],
        }
        with mock.patch.object(timeline.reviewrecord, "all_records", return_value=[payload, None]):
            found = timeline.production_records("app", 7)
        self.assertEqual(
            found,
            [
                {
                    "verdict": "block",
                    "at": T4,
                    "reviewer": "reviewer-1",
                    "author": "worker-1",
                    "findings": [{"severity": "high"}],
                }
            ],
        )

    def test_mapped_records_keep_their_verdict(self):
        payloads = [
            {
                "verdict": "block",
                "at": T4,
                "reviewer": "reviewer-1",
                "author": "worker-1",
                "findings": [{"severity": "normal"}],
            },
            {
                "verdict": "approve-with-findings",
                "at": T5,
                "reviewer": "reviewer-2",
                "author": "worker-1",
                "findings": [{"severity": "low"}],
            },
            {
                "verdict": "approve",
                "at": T6,
                "reviewer": "reviewer-3",
                "author": "worker-1",
                "findings": [],
            },
        ]
        with mock.patch.object(timeline.reviewrecord, "all_records", return_value=payloads):
            found = timeline.production_records("app", 7)
        gated = timeline.reviewrecord
        self.assertTrue(gated.fix_wanted(found[0]))
        self.assertFalse(gated.fix_wanted(found[1]))
        self.assertFalse(gated.fix_wanted(found[2]))
        self.assertTrue(gated.approves(found[2]))


class ProductionLimits(unittest.TestCase):
    def owned(self, *entries):
        return [projects.Project(name=name, unit_prefix=name, root=root) for name, root in entries]

    def maps(self, **per_project):
        return dict(per_project)

    def test_settings_win(self):
        resolved = {
            "drive.worker_resume_max": 5,
            "drive.worker_resume_backoff_s": 60.0,
            "drive.fix_round_threshold": "high",
        }
        with (
            mock.patch.object(
                timeline.projects,
                "load_all",
                return_value=self.owned(("demo", "/ops/demo")),
            ),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value=self.maps(demo={"app": "acme/app"}),
            ),
            mock.patch.object(timeline.settings, "load", return_value=resolved),
        ):
            found = timeline.production_limits("app")
        self.assertEqual(
            found, {"resume_max": 5, "resume_backoff_s": 60.0, "fix_threshold": "high"}
        )

    def test_limits_read_the_owning_project_settings_outside_any_checkout(self):
        resolved = {
            "drive.worker_resume_max": 5,
            "drive.worker_resume_backoff_s": 60.0,
            "drive.fix_round_threshold": "high",
        }

        def load(root=None, repo=None, **kwargs):
            if (root, repo) == ("/ops/demo", "app"):
                return dict(resolved)
            raise settings.SettingsError(f"no [[repo]] named {repo!r}")

        with (
            mock.patch.object(
                timeline.projects,
                "load_all",
                return_value=self.owned(("demo", "/ops/demo")),
            ),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value=self.maps(demo={"app": "acme/app"}),
            ),
            mock.patch.object(timeline.settings, "load", side_effect=load),
        ):
            found = timeline.production_limits("app")
        self.assertEqual(
            found, {"resume_max": 5, "resume_backoff_s": 60.0, "fix_threshold": "high"}
        )

    def test_limits_read_a_real_resolved_object(self):
        resolved = settings.resolve(
            project={
                "drive": {
                    "worker_resume_max": 5,
                    "worker_resume_backoff_s": 60,
                    "fix_round_threshold": "high",
                },
                "repo": [{"name": "app"}],
            },
            repo="app",
            env={},
        )
        with (
            mock.patch.object(
                timeline.projects,
                "load_all",
                return_value=self.owned(("demo", "/ops/demo")),
            ),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value=self.maps(demo={"app": "acme/app"}),
            ),
            mock.patch.object(timeline.settings, "load", return_value=resolved),
        ):
            found = timeline.production_limits("app")
        self.assertEqual(found, {"resume_max": 5, "resume_backoff_s": 60, "fix_threshold": "high"})

    def test_unreadable_settings_read_defaults(self):
        with (
            mock.patch.object(timeline.projects, "load_all", return_value=[]),
            mock.patch.object(
                timeline.settings, "load", side_effect=AssertionError("no settings read")
            ),
        ):
            found = timeline.production_limits("app")
        self.assertEqual(
            found,
            {
                "resume_max": 3,
                "resume_backoff_s": 600.0,
                "fix_threshold": "normal",
            },
        )

    def test_broken_owner_settings_read_defaults(self):
        with (
            mock.patch.object(
                timeline.projects,
                "load_all",
                return_value=self.owned(("demo", "/ops/demo")),
            ),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value=self.maps(demo={"app": "acme/app"}),
            ),
            mock.patch.object(
                timeline.settings, "load", side_effect=settings.SettingsError("nope")
            ),
        ):
            found = timeline.production_limits("app")
        self.assertEqual(
            found,
            {
                "resume_max": 3,
                "resume_backoff_s": 600.0,
                "fix_threshold": "normal",
            },
        )


class ProductionTrackerItem(unittest.TestCase):
    def test_live_item_maps(self):
        tracker = FakeTracker({("acme/app", 7): FakeTrackerItem()})
        with mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker):
            found = timeline.production_tracker_item("acme/app", 7)
        self.assertEqual(found, {"title": "Fix the thing", "state": "open", "created_at": T})
        self.assertEqual(tracker.calls, [("acme/app", 7)])

    def test_miss_reads_none(self):
        tracker = FakeTracker()
        with mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker):
            self.assertIsNone(timeline.production_tracker_item("acme/app", 7))

    def test_strict_outage_propagates_but_miss_does_not(self):
        from korapy import tracker as tracker_iface

        class Outage(FakeTracker):
            def item(self, repo, number):
                raise tracker_iface.TrackerError("boom")

        outage = Outage()
        with mock.patch.object(timeline.trackers, "production_tracker", return_value=outage):
            self.assertRaises(
                tracker_iface.TrackerError,
                timeline.production_tracker_item,
                "acme/app",
                7,
                strict=True,
            )
            self.assertIsNone(timeline.production_tracker_item("acme/app", 7))
        miss = FakeTracker()
        with mock.patch.object(timeline.trackers, "production_tracker", return_value=miss):
            self.assertIsNone(timeline.production_tracker_item("acme/app", 7, strict=True))


class ProductionPulls(unittest.TestCase):
    def test_stored_open_pull_needs_no_listing(self):
        tracker = FakeTracker()
        tracker.pulls_index = lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("listing ran")
        )
        with mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker):
            found = timeline.production_pulls("acme/app", 7, [{"number": 12, "state": "open"}])
        self.assertEqual(found, {"number": 12, "state": "open", "merged_at": None})

    def test_index_fallback_names_the_merged_pull(self):
        from korapy import tracker as tracker_iface

        item = tracker_iface.TrackerItem(
            repo="acme/app",
            number=9,
            kind="pr",
            title="Fix the thing",
            body="",
            state="merged",
            author="",
            labels=(),
            priority="",
            assignees=(),
            url="https://example.com/acme/app/9",
            updated_at=T7,
            from_fork=False,
            merged_at=T6,
        )
        index = mock.Mock()
        index.by_issue = {7: [item]}
        index.complete = True

        class IndexTracker(FakeTracker):
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                return index

        with mock.patch.object(
            timeline.trackers, "production_tracker", return_value=IndexTracker()
        ):
            found = timeline.production_pulls("acme/app", 7, [])
        self.assertEqual(found, {"number": 9, "state": "merged", "merged_at": T6})

    def test_partial_listing_without_a_hit_reads_none(self):
        index = mock.Mock()
        index.by_issue = {}
        index.complete = False

        class IndexTracker(FakeTracker):
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                return index

        with mock.patch.object(
            timeline.trackers, "production_tracker", return_value=IndexTracker()
        ):
            self.assertIsNone(timeline.production_pulls("acme/app", 7, []))

    def test_complete_listing_without_a_hit_reads_empty(self):
        index = mock.Mock()
        index.by_issue = {}
        index.complete = True

        class IndexTracker(FakeTracker):
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                return index

        with mock.patch.object(
            timeline.trackers, "production_tracker", return_value=IndexTracker()
        ):
            self.assertEqual(timeline.production_pulls("acme/app", 7, []), {})


class ProductionForge(unittest.TestCase):
    def pull(self):
        from korapy import forge as forge_iface

        return forge_iface.PullRequest(
            repo="acme/app",
            number=12,
            state="open",
            base_ref="master",
            base_sha="a" * 40,
            head_ref="feat/7-x",
            head_sha="b" * 40,
            author="author-1",
            from_fork=False,
            labels=(),
            checks_state="passing",
            merge_sha=None,
            opened_at=T3,
        )

    def test_pull_maps_to_plain_data(self):
        forge = mock.Mock()
        forge.pull_request.return_value = self.pull()
        with mock.patch.object(timeline.trackers, "production_forge", return_value=forge):
            found = timeline.production_forge("acme/app", 12)
        self.assertEqual(
            found,
            {
                "state": "open",
                "head_sha": "b" * 40,
                "opened_at": T3,
                "checks_state": "passing",
                "checks_pending": 0,
            },
        )

    def test_outage_reads_none(self):
        from korapy import forge as forge_iface

        forge = mock.Mock()
        forge.pull_request.side_effect = forge_iface.ForgeError("down")
        with mock.patch.object(timeline.trackers, "production_forge", return_value=forge):
            self.assertIsNone(timeline.production_forge("acme/app", 12))


def cold_params(**over):
    """An assemble bundle over local fakes plus refusing network readers."""
    params = {
        "resolve": lambda repo: ("app", "acme/app"),
        "store": lambda tracker_repo, number: {
            "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
            "pulls": [],
            "claim": None,
        },
        "journal": lambda tracker_repo, number: [],
        "registry": lambda short_repo, tracker_repo, number: [],
        "records": lambda short_repo, number: [],
        "tracker": lambda tracker_repo, number: (_ for _ in ()).throw(
            AssertionError("tracker ran on a cold cache")
        ),
        "pulls": lambda tracker_repo, number, stored: (_ for _ in ()).throw(
            AssertionError("pulls listing ran on a cold cache")
        ),
        "forge": lambda tracker_repo, number: (_ for _ in ()).throw(
            AssertionError("forge ran on a cold cache")
        ),
        "limits": lambda short_repo: {
            "resume_max": 3,
            "resume_backoff_s": 600.0,
            "fix_threshold": "normal",
        },
        "created_cache": {},
        "checks_cache": {},
        "pulls_cache": {},
        "wait_for_forge": False,
    }
    params.update(over)
    return params


def warm_caches():
    """Forge-fed caches as a background refresh would leave them."""
    return (
        {("acme/app", 7): T},
        {("acme/app", 12): ("abc123", T3, "passing", 0, NOW)},
        {("acme/app", 7): ({"number": 12, "state": "open", "merged_at": None}, NOW)},
    )


class AssembleColdCache(unittest.TestCase):
    def test_cold_cache_never_calls_network(self):
        found = timeline.assemble_bundle("app", 7, now=NOW, **cold_params())
        self.assertTrue(found["partial"])
        doc = timeline.build_timeline(found, NOW)
        check_shape(self, doc)
        self.assertTrue(doc["partial"])
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "unknown")
        self.assertEqual(steps["checks"]["state"], "unknown")
        self.assertEqual(steps["pull"]["state"], "unknown")

    def test_unknown_ticket_still_404s_on_a_cold_cache(self):
        params = cold_params(
            store=lambda tracker_repo, number: {
                "issue": None,
                "pulls": [],
                "claim": None,
            },
            tracker=lambda tracker_repo, number: None,
            pulls=lambda tracker_repo, number, stored: None,
        )
        self.assertRaises(
            timeline.TicketUnknown, timeline.assemble_bundle, "app", 7, now=NOW, **params
        )

    def test_cold_closed_ticket_reads_unknown_until_warm(self):
        closed_store = {
            "issue": {"title": "Fix the thing", "state": "closed", "updated_at": T7},
            "pulls": [],
            "claim": None,
        }
        created_cache, checks_cache, pulls_cache = {}, {}, {}
        cold = timeline.assemble_bundle(
            "app", 7, now=NOW, **cold_params(store=lambda tracker_repo, number: closed_store)
        )
        self.assertTrue(cold["partial"])
        cold_doc = timeline.build_timeline(cold, NOW)
        check_shape(self, cold_doc)
        cold_steps = main_steps(cold_doc)
        for key in ("pull", "review", "fixes", "approved", "checks", "merged"):
            with self.subTest(step=key):
                self.assertEqual(cold_steps[key]["state"], "unknown", key)
        warm = timeline.assemble_bundle(
            "app",
            7,
            now=NOW,
            **cold_params(
                store=lambda tracker_repo, number: closed_store,
                tracker=lambda tracker_repo, number: {
                    "title": "Fix the thing",
                    "state": "closed",
                    "created_at": T,
                },
                pulls=lambda tracker_repo, number, stored: {
                    "number": 12,
                    "state": "merged",
                    "merged_at": T6,
                },
                forge=lambda tracker_repo, number: {
                    "state": "merged",
                    "head_sha": "abc123",
                    "opened_at": T3,
                    "checks_state": "passing",
                    "checks_pending": 0,
                },
                created_cache=created_cache,
                checks_cache=checks_cache,
                pulls_cache=pulls_cache,
                wait_for_forge=True,
            ),
        )
        self.assertFalse(warm["partial"])
        warm_doc = timeline.build_timeline(warm, NOW)
        check_shape(self, warm_doc)
        warm_steps = main_steps(warm_doc)
        self.assertEqual(warm_steps["pull"]["state"], "done")
        self.assertEqual(warm_steps["pull"]["detail"], "pull 12 merged")
        self.assertEqual(warm_steps["checks"]["state"], "done")
        self.assertEqual(warm_steps["merged"]["state"], "done")

    def test_warm_closed_never_pulled_reads_skipped(self):
        closed_store = {
            "issue": {"title": "Fix the thing", "state": "closed", "updated_at": T7},
            "pulls": [],
            "claim": None,
        }
        found = timeline.assemble_bundle(
            "app",
            7,
            now=NOW,
            **cold_params(
                store=lambda tracker_repo, number: closed_store,
                tracker=lambda tracker_repo, number: {
                    "title": "Fix the thing",
                    "state": "closed",
                    "created_at": T,
                },
                pulls=lambda tracker_repo, number, stored: {},
                forge=lambda tracker_repo, number: (_ for _ in ()).throw(
                    AssertionError("no pull, no forge read")
                ),
                wait_for_forge=True,
            ),
        )
        self.assertFalse(found["partial"])
        self.assertEqual(found["pull"], {})
        doc = timeline.build_timeline(found, NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        for key in ("pull", "review", "fixes", "approved"):
            with self.subTest(step=key):
                self.assertEqual(steps[key]["state"], "skipped", key)

    def test_tracker_only_known_answers_partial(self):
        seen = []
        params = cold_params(
            store=lambda tracker_repo, number: {
                "issue": None,
                "pulls": [],
                "claim": None,
            },
            tracker=lambda tracker_repo, number: (
                seen.append((tracker_repo, number))
                or {"title": "Fix the thing", "state": "open", "created_at": T}
            ),
        )
        found = timeline.assemble_bundle("app", 7, now=NOW, **params)
        self.assertEqual(seen, [("acme/app", 7)])
        self.assertTrue(found["partial"])
        doc = timeline.build_timeline(found, NOW)
        self.assertEqual(main_steps(doc)["filed"]["state"], "done")

    def test_warm_cache_needs_no_network(self):
        created, checks, pulls = warm_caches()
        params = cold_params(created_cache=created, checks_cache=checks, pulls_cache=pulls)
        found = timeline.assemble_bundle("app", 7, now=NOW, **params)
        self.assertFalse(found["partial"])
        doc = timeline.build_timeline(found, NOW)
        check_shape(self, doc)
        steps = main_steps(doc)
        self.assertEqual(steps["filed"]["state"], "done")
        self.assertEqual(steps["pull"]["detail"], "pull 12 open")
        self.assertEqual(steps["checks"]["state"], "done")

    def test_refresh_fills_caches_for_the_next_poll(self):
        created, checks, pulls = {}, {}, {}
        full = timeline.assemble_bundle(
            "app",
            7,
            now=NOW,
            **cold_params(
                tracker=lambda tracker_repo, number: {
                    "title": "Fix the thing",
                    "state": "open",
                    "created_at": T,
                },
                pulls=lambda tracker_repo, number, stored: {
                    "number": 12,
                    "state": "open",
                    "merged_at": None,
                },
                forge=lambda tracker_repo, number: {
                    "state": "open",
                    "head_sha": "abc123",
                    "opened_at": T3,
                    "checks_state": "passing",
                    "checks_pending": 0,
                },
                created_cache=created,
                checks_cache=checks,
                pulls_cache=pulls,
                wait_for_forge=True,
            ),
        )
        self.assertFalse(full["partial"])
        self.assertEqual(created, {("acme/app", 7): T})
        self.assertIn(("acme/app", 12), checks)
        self.assertIn(("acme/app", 7), pulls)
        params = cold_params(created_cache=created, checks_cache=checks, pulls_cache=pulls)
        found = timeline.assemble_bundle("app", 7, now=NOW, **params)
        self.assertFalse(found["partial"])

    def test_stale_checks_are_served_while_the_refresh_runs(self):
        stale = {("acme/app", 12): ("abc123", T3, "passing", 0, NOW - 600.0)}
        store = dict(cold_params()["store"]("acme/app", 7))
        store["pulls"] = [{"number": 12, "state": "open", "updated_at": T3}]
        params = cold_params(store=lambda tracker_repo, number: store, checks_cache=stale)
        found = timeline.assemble_bundle("app", 7, now=NOW, **params)
        self.assertTrue(found["partial"])
        self.assertEqual(found["checks"], {"state": "passing", "pending": 0})

    def test_incomplete_listing_caches_a_short_negative(self):
        calls = []

        def pulls(tracker_repo, number, stored):
            calls.append((tracker_repo, number))
            return None

        created_cache = {}
        pulls_cache = {}
        full = timeline.assemble_bundle(
            "app",
            7,
            now=NOW,
            **cold_params(
                tracker=lambda tracker_repo, number: {
                    "title": "Fix the thing",
                    "state": "open",
                    "created_at": T,
                },
                pulls=pulls,
                forge=lambda tracker_repo, number: (_ for _ in ()).throw(
                    AssertionError("no pull, no forge read")
                ),
                created_cache=created_cache,
                pulls_cache=pulls_cache,
                wait_for_forge=True,
            ),
        )
        self.assertFalse(full["partial"])
        self.assertIsNone(full["pull"])
        self.assertEqual(pulls_cache, {("acme/app", 7): (None, NOW)})
        found = timeline.assemble_bundle(
            "app",
            7,
            now=NOW,
            **cold_params(created_cache=created_cache, pulls_cache=pulls_cache),
        )
        self.assertFalse(found["partial"])
        self.assertIsNone(found["pull"])
        self.assertEqual(calls, [("acme/app", 7)])
        later = timeline.assemble_bundle(
            "app",
            7,
            now=NOW + timeline.PULLS_NEGATIVE_TTL_S + 1,
            **cold_params(created_cache=created_cache, pulls_cache=pulls_cache),
        )
        self.assertTrue(later["partial"])
        self.assertIsNone(later["pull"])
        self.assertEqual(calls, [("acme/app", 7)])


class TimelineRouteSpelling(ServeCase):
    def get_json(self, server, target):
        status, headers, body = self.fetch(server, "GET", target)
        self.assertEqual(headers.get("Content-Type"), "application/json")
        return status, json.loads(body)

    def ops(self, entries):
        ops = tempfile.mkdtemp(prefix="korapy-timeline-ops-")
        self.addCleanup(shutil.rmtree, ops, True)
        clone = os.path.join(ops, "clone")
        os.makedirs(os.path.join(clone, ".git"))
        lines = "".join(
            f'[[repo]]\nname = "{name}"\nclone = {{ path = "clone" }}\n' for name in entries
        )
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(lines)
        return ops

    def test_short_and_tracker_spellings_answer_the_same_document(self):
        ops = self.ops(["app"])
        owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
        tracker = QuietTracker({("acme/app", 7): FakeTrackerItem()})
        with (
            mock.patch.object(timeline.projects, "load_all", return_value=owned),
            mock.patch.object(
                timeline.repomaps,
                "production_repo_maps",
                return_value={"demo": {"app": "acme/app"}},
            ),
            mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
            mock.patch.object(
                timeline.trackers,
                "production_forge",
                side_effect=RuntimeError("no forge in this test"),
            ),
        ):
            server, _ = self.start_server(FakeBuilder(healthy_doc()))
            short_status, short_doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
            self.assertEqual(short_status, 200)
            self.assertEqual(short_doc["ref"], "app#7")
            self.assertTrue(short_doc["partial"])
            server.state.join_timeline_threads(timeout=10)
            warm_status, warm_doc = self.get_json(server, "/v1/timeline?repo=app&number=7")
            tracker_status, tracker_doc = self.get_json(
                server, "/v1/timeline?repo=acme/app&number=7"
            )
            server.state.join_timeline_threads(timeout=10)
            self.assertEqual(warm_status, 200)
            self.assertEqual(tracker_status, 200)
        self.assertEqual(warm_doc["partial"], False)
        self.assertEqual(tracker_doc, warm_doc)
        self.assertEqual(tracker_doc["ref"], "app#7")
        self.addCleanup(release_threads, server)

    def test_checkout_spelling_answers_partial_without_registration(self):
        ops = self.ops(["local"])
        tracker = QuietTracker({("local", 7): FakeTrackerItem()})
        old = os.getcwd()
        os.chdir(ops)
        try:
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=[]),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(
                    timeline.trackers,
                    "production_forge",
                    side_effect=RuntimeError("no forge in this test"),
                ),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                status, doc = self.get_json(server, "/v1/timeline?repo=local&number=7")
                server.state.join_timeline_threads(timeout=10)
        finally:
            os.chdir(old)
        self.assertEqual(status, 200)
        self.assertEqual(doc["ref"], "local#7")
        self.assertTrue(doc["partial"])
        self.addCleanup(release_threads, server)


def release_threads(server):
    """Drain any timeline refresh the test left behind (cleanup order)."""
    try:
        server.state.join_timeline_threads(timeout=10)
    except Exception:  # noqa: BLE001 - cleanup never fails the test
        pass


class TimelineSlowForgeBudget(ServeCase):
    def test_cold_request_answers_partial_without_touching_the_slow_forge(self):
        calls = []
        release = threading.Event()
        timer = threading.Timer(8.0, release.set)
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)

        def slow_pull_request(repo, number):
            self.assertTrue(release.wait(timeout=10))
            calls.append((repo, number))
            return SimpleNamespace(
                state="open",
                head_sha="abc123",
                opened_at=T3,
                checks_state="passing",
                checks_pending=0,
            )

        forge = mock.Mock()
        forge.pull_request.side_effect = slow_pull_request
        tracker = QuietTracker({("acme/app", 7): FakeTrackerItem()})
        board_store = {
            "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
            "pulls": [{"number": 12, "state": "open", "updated_at": T3}],
            "claim": None,
        }

        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
                mock.patch.object(timeline, "production_store", return_value=board_store),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(timeline.trackers, "production_forge", return_value=forge),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                status, headers, body = self.fetch(server, "GET", "/v1/timeline?repo=app&number=7")
                self.assertEqual(status, 200)
                doc = json.loads(body)
                self.assertTrue(doc["partial"])
                self.assertEqual(calls, [])
                release.set()
                server.state.join_timeline_threads(timeout=10)
                status, _, body = self.fetch(server, "GET", "/v1/timeline?repo=app&number=7")
        self.assertEqual(status, 200)
        doc = json.loads(body)
        self.assertFalse(doc["partial"])
        self.assertEqual(calls, [("acme/app", 12)])

    def test_cold_tracker_only_request_waits_out_the_one_tracker_read(self):
        tracker_calls = []
        forge_calls = []
        release = threading.Event()
        timer = threading.Timer(2.0, release.set)
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)

        def slow_item(repo, number):
            self.assertTrue(release.wait(timeout=10))
            tracker_calls.append((repo, number))
            return FakeTrackerItem()

        tracker = mock.Mock()
        tracker.item.side_effect = slow_item
        tracker.pulls_index.return_value = SimpleNamespace(by_issue={}, complete=True)
        forge = mock.Mock()
        forge.pull_request.side_effect = lambda repo, number: (
            forge_calls.append((repo, number))
            or (_ for _ in ()).throw(AssertionError("forge ran on a cold cache"))
        )
        board_store = {"issue": None, "pulls": [], "claim": None}

        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
                mock.patch.object(timeline, "production_store", return_value=board_store),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(timeline.trackers, "production_forge", return_value=forge),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                status, headers, body = self.fetch(server, "GET", "/v1/timeline?repo=app&number=7")
                self.assertEqual(status, 200)
                doc = json.loads(body)
                self.assertTrue(doc["partial"])
                server.state.join_timeline_threads(timeout=10)
        # The one synchronous tracker read is the documented exception
        # to cold-never-blocks: without it a tracker-only ticket would
        # 404 instead of answering partial. The forge stays untouched.
        self.assertEqual(tracker_calls, [("acme/app", 7)])
        self.assertEqual(forge_calls, [])
        self.assertEqual(doc["ref"], "app#7")


class TimelineRefreshSingleFlight(ServeCase):
    def test_concurrent_cold_polls_share_one_refresh(self):
        release = threading.Event()
        tracker = mock.Mock()
        tracker.calls = []

        def blocking_item(repo, number):
            tracker.calls.append((repo, number))
            assert release.wait(timeout=10)
            return FakeTrackerItem()

        tracker.item.side_effect = blocking_item
        tracker.pulls_index.side_effect = AssertionError("listing ran with a stored pull")
        forge = mock.Mock()
        forge.pull_request.return_value = SimpleNamespace(
            state="open",
            head_sha="abc123",
            opened_at=T3,
            checks_state="passing",
            checks_pending=0,
        )
        board_store = {
            "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
            "pulls": [{"number": 12, "state": "open", "updated_at": T3}],
            "claim": None,
        }
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
                mock.patch.object(timeline, "production_store", return_value=board_store),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(timeline.trackers, "production_forge", return_value=forge),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                first = server.state.timeline_bundle("app", 7)
                second = server.state.timeline_bundle("app", 7)
                self.assertTrue(first["partial"])
                self.assertTrue(second["partial"])
                release.set()
                server.state.join_timeline_threads(timeout=10)
                self.assertEqual(tracker.calls, [("acme/app", 7)])
                self.assertFalse(server.state.timeline_bundle("app", 7)["partial"])

    def test_spellings_of_one_ticket_share_one_refresh(self):
        release = threading.Event()
        tracker = mock.Mock()
        tracker.calls = []

        def blocking_item(repo, number):
            tracker.calls.append((repo, number))
            assert release.wait(timeout=10)
            return FakeTrackerItem()

        tracker.item.side_effect = blocking_item
        tracker.pulls_index.side_effect = AssertionError("listing ran with a stored pull")
        forge = mock.Mock()
        forge.pull_request.return_value = SimpleNamespace(
            state="open",
            head_sha="abc123",
            opened_at=T3,
            checks_state="passing",
            checks_pending=0,
        )
        board_store = {
            "issue": {"title": "Fix the thing", "state": "open", "updated_at": T7},
            "pulls": [{"number": 12, "state": "open", "updated_at": T3}],
            "claim": None,
        }
        with tempfile.TemporaryDirectory(prefix="korapy-timeline-ops-") as ops:
            clone = os.path.join(ops, "clone")
            os.makedirs(os.path.join(clone, ".git"))
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\nclone = { path = "clone" }\n')
            owned = [projects.Project(name="demo", unit_prefix="demo", root=ops)]
            with (
                mock.patch.object(timeline.projects, "load_all", return_value=owned),
                mock.patch.object(
                    timeline.repomaps,
                    "production_repo_maps",
                    return_value={"demo": {"app": "acme/app"}},
                ),
                mock.patch.object(timeline, "production_store", return_value=board_store),
                mock.patch.object(timeline.trackers, "production_tracker", return_value=tracker),
                mock.patch.object(timeline.trackers, "production_forge", return_value=forge),
            ):
                server, _ = self.start_server(FakeBuilder(healthy_doc()))
                first = server.state.timeline_bundle("app", 7)
                second = server.state.timeline_bundle("acme/app", 7)
                self.assertTrue(first["partial"])
                self.assertTrue(second["partial"])
                release.set()
                server.state.join_timeline_threads(timeout=10)
                self.assertEqual(tracker.calls, [("acme/app", 7)])
                self.assertFalse(server.state.timeline_bundle("app", 7)["partial"])
                self.assertFalse(server.state.timeline_bundle("acme/app", 7)["partial"])


GOLDEN_NOW = NOW


def golden_bundle():
    """The canonical bundle behind the API doc's golden example."""
    journal = [
        journal_event("start", T1, kind="start", reason="started"),
        journal_event("release", T2, agent="worker-1"),
    ]
    agents = [agent("worker-1", "worker", T1, ended=T2, outcome="ok")]
    records = [
        record("reviewer-a", "block", T4, ["normal", "normal"]),
        record("reviewer-b", "block", T5, ["high"]),
    ]
    return bundle(
        claim_at=T1,
        claim_agent="worker-1",
        journal=journal,
        agents=agents,
        records=records,
        pull={"number": 12, "state": "open", "opened_at": T3},
        checks={"state": "pending", "pending": 2},
    )


class TimelineGolden(unittest.TestCase):
    def test_docs_golden_matches_the_builder_shape(self):
        doc = timeline.build_timeline(golden_bundle(), GOLDEN_NOW)
        check_shape(self, doc)
        with open("docs/05-dashboard-api.md", encoding="utf-8") as handle:
            text = handle.read()
        marker = "#### Timeline golden example"
        self.assertIn(marker, text)
        fence = text.index("```json", text.index(marker))
        golden = json.loads(text[fence + len("```json") : text.index("```", fence + 1)])
        self.assertEqual(set(golden), set(doc))
        self.assertEqual(
            [(row["key"], row["state"]) for row in golden["steps"]],
            [(row["key"], row["state"]) for row in doc["steps"]],
        )
        self.assertEqual(golden, doc)
