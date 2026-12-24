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


class GatherAnsweredFilterTest(unittest.TestCase):
    OPTIONS_BODY = "Pick one:\n\nOptions:\n1. close as already landed\n2. ship it\n"

    def board_item(self, repo="app", number=12, **fields):
        from typing import Any

        from korapy import board

        values: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "kind": "issue",
            "title": f"Title {number}",
            "body": self.OPTIONS_BODY,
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

    def gather(self, item, comments, *, now, claims=(), max_age_s=86400):
        from korapy import needsyou

        class FakeStore:
            def items(self, state=None):
                return [item]

            def claims_all(self):
                return {key: object() for key in claims}

        return needsyou.gather(
            store=FakeStore(),
            project_by_repo={"app": "proj"},
            comments_for=lambda repo, number: list(comments),
            now=now,
            answered_max_age_s=max_age_s,
        )

    def answer_body(self, repo="app", number=12, chosen="close as already landed"):
        return answer.comment_body(
            marker=answer.marker_line(repo, number), chosen=chosen, option=1, total=2
        )

    def test_fresh_answer_lists_nothing(self):
        item = self.board_item(tracker_updated_at=1000.0)
        found = self.gather(item, [self.answer_body()], now=1000.0 + 100)
        self.assertEqual(found["decisions"], [])

    def test_claimed_answer_lists_nothing_even_when_stale(self):
        item = self.board_item(tracker_updated_at=1000.0)
        found = self.gather(item, [self.answer_body()], now=1000.0 + 90000, claims={("app", 12)})
        self.assertEqual(found["decisions"], [])

    def test_stale_unclaimed_answer_lists(self):
        item = self.board_item(tracker_updated_at=1000.0)
        found = self.gather(item, [self.answer_body()], now=1000.0 + 90000)
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])

    def test_no_comment_reader_lists_as_before(self):
        from korapy import needsyou

        item = self.board_item(tracker_updated_at=1000.0)

        class FakeStore:
            def items(self, state=None):
                return [item]

            def claims_all(self):
                return {}

        found = needsyou.gather(
            store=FakeStore(),
            project_by_repo={"app": "proj"},
            now=1000.0 + 90000,
            answered_max_age_s=86400,
        )
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])


class RunAnswerSettlementTest(unittest.TestCase):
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
            "agent": "drive-abc",
            "extra": {},
        }
        values.update(fields)
        return board.Item(**values)

    def settle(self, items, comments_by_key, **kwargs):
        import io as _io

        out = _io.StringIO()
        err = _io.StringIO()
        params = {
            "driven": {"proj": ["app"]},
            "live_units": set(),
            "comments_for": lambda repo, number: list(comments_by_key[(repo, number)]),
            "now": 2000.0,
            "out": out,
            "err": err,
        }
        params.update(kwargs)
        result = drive._run_answer_settlement(items, **params)
        return result, out.getvalue()

    def test_close_goes_through_the_tracker(self):
        closed = []

        class FakeTracker:
            def close(self, repo, number):
                closed.append((repo, number))

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        result, _ = self.settle(
            [self.board_item()],
            {("app", 12): [body]},
            tracker_factory=lambda repo: FakeTracker(),
            launcher=no_launch,
        )
        self.assertEqual(result["closed"], [("app", 12)])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(closed, [("app", 12)])

    def test_resume_goes_through_the_launcher(self):
        launched = []

        def fake_launch(*args, **kwargs):
            launched.append((args, kwargs))
            return "unit-1"

        def no_tracker(repo):
            raise AssertionError("no close for a resume answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        result, _ = self.settle(
            [self.board_item()],
            {("app", 12): [body]},
            tracker_factory=no_tracker,
            launcher=fake_launch,
        )
        self.assertEqual(result["resumed"], [("app", 12)])
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(launched), 1)

    def test_live_unit_settles_nothing(self):
        calls = []

        def fail_tracker(repo):
            calls.append(("tracker", repo))
            raise AssertionError("no tracker read settles a live ticket")

        def fail_launch(*args, **kwargs):
            calls.append(("launch", args))
            raise AssertionError("no resume for a live ticket")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result, _ = self.settle(
            [self.board_item()],
            {("app", 12): [body]},
            live_units={("app", 12)},
            tracker_factory=fail_tracker,
            launcher=fail_launch,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(calls, [])

    def test_unreadable_comments_defer_the_followup(self):
        calls = []

        def fail_tracker(repo):
            calls.append(repo)
            raise AssertionError("no close without the answer")

        def fail_launch(*args, **kwargs):
            calls.append(args)
            raise AssertionError("no resume without the answer")

        def bad_comments(repo, number):
            raise RuntimeError("tracker unreachable")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        assert body is not None
        result, logged = self.settle(
            [self.board_item()],
            {},
            comments_for=bad_comments,
            tracker_factory=fail_tracker,
            launcher=fail_launch,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(calls, [])
        self.assertIn("unreadable", logged)

    def test_refused_close_defers_for_the_next_pass(self):
        from korapy import tracker as iface

        class RefusingTracker:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused")

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        import io as _io

        out = _io.StringIO()
        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result = drive.settle_answers(
            [("app", 12, "close")],
            tracker_factory=lambda repo: RefusingTracker(),
            resume_one=no_launch,
            events=[],
            now=2000.0,
            out=out,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("left open", out.getvalue())

    def test_unclaimed_close_answer_closes_without_a_holder(self):
        closed = []

        class FakeTracker:
            def close(self, repo, number):
                closed.append((repo, number))

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result, _ = self.settle(
            [self.board_item(agent="")],
            {("app", 12): [body]},
            tracker_factory=lambda repo: FakeTracker(),
            launcher=no_launch,
        )
        self.assertEqual(result["closed"], [("app", 12)])
        self.assertEqual(result["refused"], [])
        self.assertEqual(closed, [("app", 12)])

    def test_foreign_holder_close_answer_closes_without_resuming(self):
        closed = []

        class FakeTracker:
            def close(self, repo, number):
                closed.append((repo, number))

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result, _ = self.settle(
            [self.board_item(agent="other-fleet-1")],
            {("app", 12): [body]},
            tracker_factory=lambda repo: FakeTracker(),
            launcher=no_launch,
        )
        self.assertEqual(result["closed"], [("app", 12)])
        self.assertEqual(closed, [("app", 12)])

    def test_unclaimed_resume_answer_refuses_without_launching(self):
        def no_launch(*args, **kwargs):
            raise AssertionError("no resume without a managed holder")

        def no_tracker(repo):
            raise AssertionError("no close for a resume answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        result, _ = self.settle(
            [self.board_item(agent="")],
            {("app", 12): [body]},
            tracker_factory=no_tracker,
            launcher=no_launch,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("unclaimed", result["refused"][0][2])

    def stale_close(self, updated=1000.0, **kwargs):
        from korapy import tracker as iface

        labeled = []
        events = []

        class RefusingCloser:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused for app#12")

            def add_label(self, repo, number, label):
                labeled.append((repo, number, label))

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        params = {
            "tracker_factory": lambda repo: RefusingCloser(),
            "launcher": no_launch,
            "events": events,
        }
        params.update(kwargs)
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=updated)],
            {("app", 12): [body]},
            **params,
        )
        return result, logged, labeled, events

    def test_stale_close_refusal_restores_needs_decision(self):
        from korapy import tracker as iface

        result, logged, labeled, events = self.stale_close(updated=1000.0, answered_max_age_s=60)
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(labeled, [("app", 12, iface.NEEDS_DECISION)])
        self.assertIn("lists again", logged)
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

    def test_fresh_close_refusal_retries_without_relabeling(self):
        result, logged, labeled, events = self.stale_close(updated=1990.0, answered_max_age_s=60)
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(labeled, [])
        self.assertEqual(events, [])
        self.assertIn("left open", logged)

    def test_close_refusal_without_window_never_relabels(self):
        result, logged, labeled, events = self.stale_close(updated=1000.0)
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(labeled, [])
        self.assertEqual(events, [])

    def test_stale_resume_refusal_keeps_retrying_without_relabeling(self):
        # Any relabel attempt would call the tracker factory, which refuses here.

        def no_tracker(repo):
            raise AssertionError("no close for a resume answer")

        def failing_launch(*args, **kwargs):
            raise RuntimeError("boom")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=no_tracker,
            launcher=failing_launch,
            answered_max_age_s=60,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)

    def resume_labels(self):
        from korapy import tracker as iface

        labeled = []

        class FakeLabels:
            def close(self, repo, number):
                raise AssertionError("no close for a resume answer")

            def add_label(self, repo, number, label):
                labeled.append((repo, number, label))

        return labeled, lambda repo: FakeLabels(), iface.NEEDS_DECISION

    def test_stale_unclaimed_resume_refusal_restores_needs_decision(self):
        labeled, tracker_factory, wanted = self.resume_labels()

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume without a managed holder")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        events = []
        result, logged = self.settle(
            [self.board_item(agent="", tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=tracker_factory,
            launcher=no_launch,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("unclaimed", result["refused"][0][2])
        self.assertEqual(labeled, [("app", 12, wanted)])
        self.assertIn("lists again", logged)
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

    def test_stale_exhausted_resume_refusal_restores_needs_decision(self):
        labeled, tracker_factory, wanted = self.resume_labels()

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume past the budget")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        events = []
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=tracker_factory,
            launcher=no_launch,
            worker_resume_max=0,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("exhausted", result["refused"][0][2])
        self.assertEqual(labeled, [("app", 12, wanted)])
        self.assertIn("lists again", logged)
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

    def test_stale_undriven_resume_refusal_restores_needs_decision(self):
        labeled, tracker_factory, wanted = self.resume_labels()

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume without a driving project")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        events = []
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            driven={},
            tracker_factory=tracker_factory,
            launcher=no_launch,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("no driving project", result["refused"][0][2])
        self.assertEqual(labeled, [("app", 12, wanted)])
        self.assertIn("lists again", logged)
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

    def test_launcher_error_quoting_a_permanent_reason_keeps_retrying(self):
        # Any relabel attempt would call the tracker factory, which refuses here.

        def no_tracker(repo):
            raise AssertionError("no label for a launcher error")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        for text in ("port unclaimed", "resumes exhausted", "no driving project"):
            with self.subTest(text=text):

                def failing_launch(*args, **kwargs):
                    raise RuntimeError(text)

                events = []
                result, _logged = self.settle(
                    [self.board_item(tracker_updated_at=1000.0)],
                    {("app", 12): [body]},
                    tracker_factory=no_tracker,
                    launcher=failing_launch,
                    answered_max_age_s=60,
                    events=events,
                )
                self.assertEqual(result["refused"], [("app", 12, text)])
                self.assertEqual(events, [])

    def test_mixed_refusals_relabel_only_the_permanent_ticket(self):
        labeled, tracker_factory, wanted = self.resume_labels()

        def failing_launch(*args, **kwargs):
            raise RuntimeError("unclaimed port")

        comments = {
            ("app", number): [
                answer.comment_body(
                    marker=answer.marker_line("app", number), chosen="ship it", option=2, total=2
                )
            ]
            for number in (12, 13)
        }
        result, _logged = self.settle(
            [
                self.board_item(number=12, tracker_updated_at=1000.0),
                self.board_item(number=13, agent="", tracker_updated_at=1000.0),
            ],
            comments,
            tracker_factory=tracker_factory,
            launcher=failing_launch,
            answered_max_age_s=60,
        )
        self.assertEqual(len(result["refused"]), 2)
        self.assertEqual(labeled, [("app", 13, wanted)])

    def test_stale_backoff_resume_refusal_keeps_retrying_without_relabeling(self):
        # Any relabel attempt would call the tracker factory, which refuses here.

        def no_tracker(repo):
            raise AssertionError("no label for a backoff wait")

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume inside the backoff window")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        resumes = {("app", 12): {"agent": "drive-abc", "count": 1, "at": 2000.0}}
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=no_tracker,
            launcher=no_launch,
            worker_resumes=resumes,
            answered_max_age_s=60,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("backoff", result["refused"][0][2])

    def test_stale_close_refusal_without_label_seam_defers(self):
        from korapy import tracker as iface

        class CloseOnlyTracker:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused for app#12")

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        events = []
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=lambda repo: CloseOnlyTracker(),
            launcher=no_launch,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("no label seam", logged)
        self.assertEqual(events, [])

    def test_stale_close_refusal_without_tracker_defers(self):
        def no_tracker(repo):
            raise KeyError(repo)

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=no_tracker,
            launcher=no_launch,
            answered_max_age_s=60,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("no tracker", logged)

    def test_relabel_rate_limit_stops_the_pass(self):
        from korapy import tracker as iface

        class ThrottledLabels:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused for app#12")

            def add_label(self, repo, number, label):
                raise iface.TrackerRateLimited("limited", 30.0)

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        with self.assertRaises(iface.TrackerRateLimited):
            self.settle(
                [self.board_item(tracker_updated_at=1000.0)],
                {("app", 12): [body]},
                tracker_factory=lambda repo: ThrottledLabels(),
                launcher=no_launch,
                answered_max_age_s=60,
            )

    def test_board_backed_stale_close_refusal_lists_again(self):
        from korapy import needsyou
        from korapy import tracker as iface

        class BoardLikeTracker:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused for app#12")

        class LabelsLikeTracker:
            def __init__(self, bodies):
                self.bodies = bodies
                self.labels = []

            def comments(self, repo, number):
                return list(self.bodies.get((repo, number), ()))

            def add_label(self, repo, number, label):
                self.labels.append((repo, number, label))

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        board_tracker = BoardLikeTracker()
        labels_tracker = LabelsLikeTracker({})

        def board_comments(repo, number):
            return getattr(board_tracker, "comments")(repo, number)

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        labels_tracker.bodies = {("app", 12): [body]}
        events = []
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {},
            tracker_factory=lambda repo: board_tracker,
            comments_for=board_comments,
            labels_tracker_factory=lambda repo: labels_tracker,
            launcher=no_launch,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(labels_tracker.labels, [("app", 12, iface.NEEDS_DECISION)])
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

        class FakeStore:
            def __init__(self, item):
                self.item = item

            def items(self, state=None):
                return [self.item]

            def claims_all(self):
                return {}

        store = FakeStore(self.board_item(labels=["needs-decision"]))
        found = needsyou.gather(
            store=store,
            project_by_repo={"app": "proj"},
            now=2000.0 + 90000,
            answered_max_age_s=60,
        )
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])

    def test_board_backed_stale_unclaimed_resume_refusal_lists_again(self):
        from korapy import needsyou
        from korapy import tracker as iface

        class BoardLikeTracker:
            def close(self, repo, number):
                raise AssertionError("no close for a resume answer")

        class LabelsLikeTracker:
            def __init__(self, bodies):
                self.bodies = bodies
                self.labels = []

            def comments(self, repo, number):
                return list(self.bodies.get((repo, number), ()))

            def add_label(self, repo, number, label):
                self.labels.append((repo, number, label))

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume without a managed holder")

        board_tracker = BoardLikeTracker()
        labels_tracker = LabelsLikeTracker({})

        def board_comments(repo, number):
            return getattr(board_tracker, "comments")(repo, number)

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(marker=marker, chosen="ship it", option=2, total=2)
        labels_tracker.bodies = {("app", 12): [body]}
        events = []
        result, logged = self.settle(
            [self.board_item(agent="", tracker_updated_at=1000.0)],
            {},
            tracker_factory=lambda repo: board_tracker,
            comments_for=board_comments,
            labels_tracker_factory=lambda repo: labels_tracker,
            launcher=no_launch,
            answered_max_age_s=60,
            events=events,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("unclaimed", result["refused"][0][2])
        self.assertEqual(labels_tracker.labels, [("app", 12, iface.NEEDS_DECISION)])
        self.assertEqual(events, [{"event": "answer-stale", "at": 2000.0, "ticket": "app#12"}])

        class FakeStore:
            def __init__(self, item):
                self.item = item

            def items(self, state=None):
                return [self.item]

            def claims_all(self):
                return {}

        store = FakeStore(self.board_item(agent="", labels=["needs-decision"]))
        found = needsyou.gather(
            store=store,
            project_by_repo={"app": "proj"},
            now=2000.0 + 90000,
            answered_max_age_s=60,
        )
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])

    def test_board_ticket_without_labels_fallback_stays_unreadable(self):
        from korapy import tracker as iface

        class BoardLikeTracker:
            def close(self, repo, number):
                raise iface.TrackerError("board-backed close refused for app#12")

        def board_comments(repo, number):
            return getattr(BoardLikeTracker(), "comments")(repo, number)

        def no_launch(*args, **kwargs):
            raise AssertionError("no resume for a close answer")

        marker = answer.marker_line("app", 12)
        body = answer.comment_body(
            marker=marker, chosen="close as already landed", option=1, total=2
        )
        result, logged = self.settle(
            [self.board_item(tracker_updated_at=1000.0)],
            {("app", 12): [body]},
            tracker_factory=lambda repo: BoardLikeTracker(),
            comments_for=board_comments,
            launcher=no_launch,
            answered_max_age_s=60,
        )
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(result["refused"], [])
        self.assertIn("unreadable", logged)


class BoardCloseRefusalTest(unittest.TestCase):
    def test_board_tracker_close_always_refuses(self):
        from korapy import tracker as iface
        from korapy.github import board as boardmod

        def no_gh(*args, **kwargs):
            raise AssertionError("a refused close never reaches gh")

        tracker = boardmod.BoardTracker(board=None, run=no_gh, max_pages=1)
        with self.assertRaises(iface.TrackerError) as ctx:
            tracker.close("app", 12)
        self.assertIn("refus", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
