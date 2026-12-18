"""Ticket 2268: an answered no-code ticket keeps holding its area.

Regression tests, written first:
- a closed ticket never holds an area, so closing frees the slot;
- an answered ticket is detected for followup (close vs resume).
"""

import unittest
from typing import Any

from korapy import answer, drive, eligibility


def row(repo="app", number=1, labels=(), agent="", pulls=(), **fields):
    values: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "title": f"Title {number}",
        "labels": list(labels),
        "priority": "high",
        "state": "open",
        "agent": agent,
        "status": "",
        "external": False,
        "pulls": pulls,
        "extra": {},
    }
    values.update(fields)
    return eligibility.TicketRow(**values)


class ClosedHolderReleasesAreaTest(unittest.TestCase):
    def test_closed_claim_holder_holds_nothing(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc", state="closed")
        self.assertIsNone(
            eligibility.area_hold(candidate, [holder], prefix="area:", hold_until_merged=True)
        )

    def test_closed_pull_holder_holds_nothing(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(
            number=34,
            labels=["area:ci"],
            state="closed",
            pulls=(eligibility.LinkedPull(number=56, state="open"),),
        )
        self.assertIsNone(
            eligibility.area_hold(candidate, [holder], prefix="area:", hold_until_merged=True)
        )

    def test_gate_passes_when_only_holder_is_closed(self):
        from korapy import admission

        candidate = drive.GateInput(
            project="blue",
            request=eligibility.StartRequest(repo="app", number=12, kind="start"),
            row=row(number=12, labels=["area:ci"]),
            wait=1000.0,
        )
        holder = row(number=34, labels=["area:ci"], agent="drive-abc", state="closed")
        gated = drive.gate(
            candidate,
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            live=frozenset(),
            limits=admission.Limits(total=4),
            quota_source=drive.QuotaSource(chains={}, stale_after=10**12),
            ledger={},
            now=2000.0,
            area_rows=[holder],
            area_prefix="area:",
            area_hold_until_merged=True,
            area_fail_open=False,
        )
        self.assertEqual(gated.verdict, "start")


class AnswerFollowupTest(unittest.TestCase):
    MARKER = "Maintainer answer on app#12"

    def test_close_option_detects_close(self):
        body = answer.comment_body(
            marker=self.MARKER, chosen="close as already landed", option=1, total=2
        )
        self.assertEqual(
            answer.pending_followup(state="open", labels=[], comments=[body], marker=self.MARKER),
            "close",
        )

    def test_other_option_detects_resume(self):
        body = answer.comment_body(
            marker=self.MARKER, chosen="ship it with docs", option=2, total=2
        )
        self.assertEqual(
            answer.pending_followup(state="open", labels=[], comments=[body], marker=self.MARKER),
            "resume",
        )

    def test_free_text_answer_resumes(self):
        body = answer.comment_body(marker=self.MARKER, note="go ahead")
        self.assertEqual(
            answer.pending_followup(state="open", labels=[], comments=[body], marker=self.MARKER),
            "resume",
        )

    def test_needs_decision_still_waiting_is_no_followup(self):
        body = answer.comment_body(
            marker=self.MARKER, chosen="close as already landed", option=1, total=2
        )
        self.assertIsNone(
            answer.pending_followup(
                state="open",
                labels=["needs-decision"],
                comments=[body],
                marker=self.MARKER,
            )
        )

    def test_closed_ticket_is_no_followup(self):
        body = answer.comment_body(
            marker=self.MARKER, chosen="close as already landed", option=1, total=2
        )
        self.assertIsNone(
            answer.pending_followup(state="closed", labels=[], comments=[body], marker=self.MARKER)
        )


class AnswerSettlementTest(unittest.TestCase):
    def board_item(self, repo="app", number=12, **fields):
        from typing import Any

        from korapy import board

        values: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "kind": "issue",
            "title": f"Title {number}",
            "body": "Body",
            "state": "open",
            "author": "operator",
            "labels": [],
            "priority": "high",
            "assignees": [],
            "url": f"https://example.com/{repo}/{number}",
            "tracker_updated_at": 1000.0,
            "extra": {},
        }
        values.update(fields)
        return board.Item(**values)

    def test_close_followup_lists_close_action(self):
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        items = [self.board_item("app", 12, labels=[])]
        due = drive.answer_followups(items, {("app", 12): [body]})
        self.assertEqual(due, [("app", 12, "close")])

    def test_resume_followup_lists_resume_action(self):
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        items = [self.board_item("app", 12, labels=[])]
        due = drive.answer_followups(items, {("app", 12): [body]})
        self.assertEqual(due, [("app", 12, "resume")])

    def test_needs_decision_still_waiting_lists_nothing(self):
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        items = [self.board_item("app", 12, labels=["needs-decision"])]
        self.assertEqual(drive.answer_followups(items, {("app", 12): [body]}), [])

    def test_settle_close_calls_tracker_close(self):
        closed = []

        class FakeTracker:
            def close(self, repo, number):
                closed.append((repo, number))

        out = __import__("io").StringIO()
        result = drive.settle_answers(
            [("app", 12, "close")],
            tracker_factory=lambda repo: FakeTracker(),
            resume_one=lambda repo, number, msg: (_ for _ in ()).throw(AssertionError("no resume")),
            events=[],
            now=2000.0,
            out=out,
        )
        self.assertEqual(result["closed"], [("app", 12)])
        self.assertEqual(closed, [("app", 12)])

    def test_settle_resume_calls_resume_seam(self):
        resumed = []

        def resume_one(repo, number, message):
            resumed.append((repo, number, message))

        out = __import__("io").StringIO()
        result = drive.settle_answers(
            [("app", 12, "resume")],
            tracker_factory=lambda repo: (_ for _ in ()).throw(AssertionError("no close")),
            resume_one=resume_one,
            events=[],
            now=2000.0,
            out=out,
        )
        self.assertEqual(result["resumed"], [("app", 12)])
        self.assertEqual(len(resumed), 1)

    def test_close_rate_limit_propagates_and_stops_the_pass(self):
        from korapy import tracker as iface

        class ThrottledTracker:
            def close(self, repo, number):
                raise iface.TrackerRateLimited("slow down", 60.0)

        out = __import__("io").StringIO()
        with self.assertRaises(iface.TrackerRateLimited):
            drive.settle_answers(
                [("app", 12, "close")],
                tracker_factory=lambda repo: ThrottledTracker(),
                resume_one=lambda repo, number, msg: (_ for _ in ()).throw(
                    AssertionError("no resume")
                ),
                events=[],
                now=2000.0,
                out=out,
            )

    def test_last_answer_wins(self):
        first = answer.comment_body(
            marker=answer.marker_line("app", 12), chosen="ship it", option=2, total=2
        )
        second = answer.comment_body(
            marker=answer.marker_line("app", 12),
            chosen="close as already landed",
            option=1,
            total=2,
        )
        self.assertEqual(
            answer.pending_followup(
                state="open",
                labels=[],
                comments=[first, second],
                marker=answer.marker_line("app", 12),
            ),
            "close",
        )


class StaleHolderReleasesAreaTest(unittest.TestCase):
    def test_stale_managed_label_holds_nothing_with_live_state(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNone(
            drive.area_refusal(
                candidate,
                [holder],
                prefix="area:",
                claims_by_key=set(),
                live_keys=set(),
            )
        )

    def test_live_claim_still_holds(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNotNone(
            drive.area_refusal(
                candidate,
                [holder],
                prefix="area:",
                claims_by_key={("app", 34)},
                live_keys=set(),
            )
        )

    def test_live_unit_still_holds_without_claim(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNotNone(
            drive.area_refusal(
                candidate,
                [holder],
                prefix="area:",
                claims_by_key=set(),
                live_keys={("app", 34)},
            )
        )

    def test_without_live_state_every_label_holds_as_before(self):
        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertIsNotNone(drive.area_refusal(candidate, [holder], prefix="area:"))

    def test_stale_holder_does_not_consume_a_shared_limit(self):
        candidate = row(number=12, labels=["area:ci"])
        stale = row(number=34, labels=["area:ci"], agent="drive-abc")
        live = row(number=35, labels=["area:ci"], agent="drive-def")
        self.assertIsNone(
            drive.area_refusal(
                candidate,
                [stale, live],
                prefix="area:",
                area_cap=2,
                claims_by_key={("app", 35)},
                live_keys=set(),
            )
        )

    def test_pure_area_hold_knows_no_staleness(self):
        # Staleness (no worker, no open pull, no claim) lives in
        # drive.area_refusal, which sees the pass's claims and live
        # units; the pure eligibility.area_hold sees labels and pulls
        # only, so a stale managed label still holds there. Only drive
        # calls area_hold, so the pass stays consistent.
        from korapy import eligibility

        candidate = row(number=12, labels=["area:ci"])
        holder = row(number=34, labels=["area:ci"], agent="drive-abc")
        self.assertEqual(
            eligibility.area_hold(candidate, [holder], prefix="area:", hold_until_merged=True),
            "ci",
        )


class StaleAnsweredAttentionTest(unittest.TestCase):
    def board_item(self, repo="app", number=12, **fields):
        from typing import Any

        from korapy import board

        values: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "kind": "issue",
            "title": f"Title {number}",
            "body": "Body",
            "state": "open",
            "author": "operator",
            "labels": [],
            "priority": "high",
            "assignees": [],
            "url": f"https://example.com/{repo}/{number}",
            "tracker_updated_at": 1000.0,
            "extra": {},
        }
        values.update(fields)
        return board.Item(**values)

    def test_fresh_answer_is_not_stale(self):
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        item = self.board_item("app", 12, labels=[], tracker_updated_at=1000.0)
        self.assertEqual(
            answer.stale_answered([item], {("app", 12): [body]}, now=1000.0 + 100, max_age_s=86400),
            [],
        )

    def test_old_answer_is_stale(self):
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        item = self.board_item("app", 12, labels=[], tracker_updated_at=1000.0)
        self.assertEqual(
            answer.stale_answered(
                [item], {("app", 12): [body]}, now=1000.0 + 90000, max_age_s=86400
            ),
            [("app", 12)],
        )


if __name__ == "__main__":
    unittest.main()
