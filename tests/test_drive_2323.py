"""Ticket 2323: revived stale label-only answers name a label they carry.

Regression tests, written first:
- a stale label-only free-text answer revives as a label-sourced
  decision that records the revival distinctly;
- its item reason names the stale answer, never the missing
  needs-decision label;
- a plain label decision keeps the label reason.
"""

import unittest
from typing import Any

from korapy import answer, board, needsyou

REVIVED_WHY = "A stale maintainer answer needs attention again; the needs-decision label is gone."
LABEL_WHY = "The needs-decision label asks for a decision; the loop will not start it."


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


def gather_rows(item, comments, *, now, claims=(), max_age_s=86400):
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


def build_item(decision):
    section = needsyou.build_section(
        now=1000.0 + 90000,
        agents=[],
        tickets=[],
        drive_view={"waits": []},
        doctor_view=[],
        holds={"loop": {"paused": False, "frozen": False}, "tickets": [], "area_locks": []},
        collected={
            "decisions": [decision],
            "claims": set(),
            "failed_checks": {},
            "urls": {("app", 12): "https://example.com/app/12"},
        },
    )
    found = [item for item in section["items"] if item["kind"] == "decision"]
    assert len(found) == 1, section["items"]
    return found[0]


class RevivedLabelOnlyAnswerTest(unittest.TestCase):
    def test_revived_row_records_revival_distinctly(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather_rows(item, [free_text_answer()], now=1000.0 + 90000)
        self.assertEqual(len(found["decisions"]), 1)
        row = found["decisions"][0]
        self.assertEqual(row["source"], "label")
        self.assertTrue(row.get("revived") is True)

    def test_revived_item_why_names_stale_answer(self):
        item = board_item(tracker_updated_at=1000.0)
        found = gather_rows(item, [free_text_answer()], now=1000.0 + 90000)
        got = build_item(found["decisions"][0])
        self.assertEqual(got["why"], REVIVED_WHY)
        self.assertNotIn("needs-decision label asks", got["why"])

    def test_plain_label_item_keeps_label_why(self):
        item = board_item(labels=["needs-decision"], tracker_updated_at=1000.0)
        found = gather_rows(item, [], now=1000.0 + 100)
        self.assertEqual(len(found["decisions"]), 1)
        self.assertFalse(found["decisions"][0].get("revived") is True)
        got = build_item(found["decisions"][0])
        self.assertEqual(got["why"], LABEL_WHY)

    def test_second_stale_answer_still_revives(self):
        item = board_item(tracker_updated_at=1000.0)
        marker = answer.marker_line("app", 12)
        second = answer.comment_body(marker=marker, note="still go")
        found = gather_rows(item, [free_text_answer(), second], now=1000.0 + 90000)
        self.assertTrue(found["decisions"][0].get("revived") is True)
        self.assertEqual(build_item(found["decisions"][0])["why"], REVIVED_WHY)

    def test_stale_answer_beside_options_block_keeps_options_why(self):
        item = board_item(
            body="Pick one:\n\nOptions:\n1. close as already landed\n2. ship it\n",
            tracker_updated_at=1000.0,
        )
        found = gather_rows(item, [free_text_answer()], now=1000.0 + 90000)
        row = found["decisions"][0]
        self.assertEqual(row["source"], "options")
        self.assertFalse(row.get("revived") is True)
        self.assertTrue(build_item(row)["why"].startswith("An Options block asks"))

    def test_stale_answer_with_label_keeps_label_why(self):
        item = board_item(labels=["needs-decision"], tracker_updated_at=1000.0)
        found = gather_rows(item, [free_text_answer()], now=1000.0 + 90000)
        row = found["decisions"][0]
        self.assertFalse(row.get("revived") is True)
        self.assertEqual(build_item(row)["why"], LABEL_WHY)

    def test_row_without_revived_key_keeps_label_why(self):
        row = {
            "repo": "app",
            "number": 12,
            "title": "Title 12",
            "project": "proj",
            "source": "label",
            "options": [],
            "options_problems": [],
            "labels": [],
        }
        self.assertEqual(build_item(row)["why"], LABEL_WHY)


if __name__ == "__main__":
    unittest.main()
