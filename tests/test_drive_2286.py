"""Ticket 2286: needs-you misses stale label-only answers without an Options block.

Regression tests, written first:
- an open ticket with a maintainer free-text answer, no needs-decision
  label and no Options block anywhere lists as a decision once it ages
  past drive.answered_max_age_s;
- a fresh answered ticket without an Options block still lists nowhere.
"""

import unittest
from typing import Any

from korapy import answer, board


def board_item(repo="app", number=12, **fields):
    values: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "kind": "issue",
        "title": f"Title {number}",
        "body": "Just do it.",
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


def gather(item, comments, *, now, claims=(), max_age_s=86400):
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


def free_text_answer(repo="app", number=12):
    return answer.comment_body(marker=answer.marker_line(repo, number), note="go ahead")


class StaleLabelOnlyAnswerTest(unittest.TestCase):
    def test_stale_label_only_answer_lists(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather(item, [free_text_answer()], now=1000.0 + 90000)
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])

    def test_fresh_label_only_answer_lists_nothing(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather(item, [free_text_answer()], now=1000.0 + 100)
        self.assertEqual(found["decisions"], [])

    def test_claimed_stale_label_only_answer_lists_nothing(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather(item, [free_text_answer()], now=1000.0 + 90000, claims={("app", 12)})
        self.assertEqual(found["decisions"], [])

    def test_unanswered_label_only_ticket_lists_nothing(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather(item, [], now=1000.0 + 90000)
        self.assertEqual(found["decisions"], [])

    def test_reanswer_still_lists_when_stale(self):
        item = board_item(tracker_updated_at=1000.0)
        marker = answer.marker_line("app", 12)
        second = answer.comment_body(marker=marker, note="still go")
        found = gather(item, [free_text_answer(), second], now=1000.0 + 90000)
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])

    def test_malformed_header_plus_stale_answer_lists_with_problems(self):
        item = board_item(body="Options:\nnotes, not options\n", tracker_updated_at=1000.0)
        found = gather(item, [free_text_answer()], now=1000.0 + 90000)
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])
        self.assertEqual(found["decisions"][0]["source"], "label")
        self.assertTrue(found["decisions"][0]["options_problems"])

    def test_offline_reader_lists_nothing(self):
        from korapy import needsyou

        item = board_item(tracker_updated_at=1000.0)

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
        self.assertEqual(found["decisions"], [])

    def test_options_source_fresh_lists_nothing(self):
        item = board_item(
            body="Pick one:\n\nOptions:\n1. close as already landed\n2. ship it\n",
            tracker_updated_at=1000.0,
        )
        body = answer.comment_body(
            marker=answer.marker_line("app", 12),
            chosen="close as already landed",
            option=1,
            total=2,
        )
        found = gather(item, [body], now=1000.0 + 100)
        self.assertEqual(found["decisions"], [])

    def test_options_source_stale_lists(self):
        item = board_item(
            body="Pick one:\n\nOptions:\n1. close as already landed\n2. ship it\n",
            tracker_updated_at=1000.0,
        )
        body = answer.comment_body(
            marker=answer.marker_line("app", 12),
            chosen="close as already landed",
            option=1,
            total=2,
        )
        found = gather(item, [body], now=1000.0 + 90000)
        self.assertEqual([row["ref"] for row in found["decisions"]], ["app#12"])
        self.assertEqual(found["decisions"][0]["source"], "options")


if __name__ == "__main__":
    unittest.main()
