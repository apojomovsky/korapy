"""Tests for `korapy answer`: the maintainer's answer on a ticket.

Offline: every tracker effect goes through the in-memory
``FakeTracker``; the ops root is a temp dir and no subprocess, network
or state dir is touched.
"""

import argparse
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from korapy import answer, answercli, options
from korapy import tracker as iface
from tests.test_tracker import FakeTracker, reading

TRACKER_REPO = "acme/demo"
ENTRY = "demo"
NUMBER = 7
BODY = "Pick one.\n\nOptions:\n1. cache on disk\n2. cache in memory (recommended)\n3. no cache\n"


def fake_tracker(body=BODY, labels=("ready", "needs-decision"), number=NUMBER):
    item = reading(
        repo=TRACKER_REPO,
        number=number,
        body=body,
        labels=labels,
        updated_at=1000.0,
    )
    return FakeTracker([item], labels=[(TRACKER_REPO, labels)])


class ParseOptionsTest(unittest.TestCase):
    def test_counts_and_texts_in_order(self):
        self.assertEqual(
            options.parse_options(BODY),
            ["cache on disk", "cache in memory", "no cache"],
        )

    def test_paren_markers_and_case_insensitive_header(self):
        body = "options:\n1) first\n2) second\n"
        self.assertEqual(options.parse_options(body), ["first", "second"])

    def test_recommended_marker_strips_from_text(self):
        body = "Options:\n1. cache in memory (recommended)\n2. no cache\n"
        self.assertEqual(options.parse_options(body), ["cache in memory", "no cache"])

    def test_no_block_reads_none(self):
        self.assertIsNone(options.parse_options("Just do it."))
        self.assertIsNone(options.parse_options(""))
        self.assertIsNone(options.parse_options(None))

    def test_header_with_no_options_reads_none(self):
        self.assertIsNone(options.parse_options("Options:\n"))
        self.assertIsNone(options.parse_options("Options:\nnotes, not options\n"))

    def test_stops_at_the_first_blank_line(self):
        body = "Options:\n1. first\n2. second\n\n1. not an option, a later list\n"
        self.assertEqual(options.parse_options(body), ["first", "second"])

    def test_recommended_detection(self):
        self.assertTrue(options.recommended(BODY))
        self.assertFalse(options.recommended("Options:\n1. first\n2. second\n"))
        self.assertFalse(options.recommended("no block"))

    def test_hostile_whitespace_cleans_the_same_way(self):
        self.assertEqual(options.clean_text("  cache\n\t in   memory  "), "cache in memory")
        self.assertEqual(options.clean_text(None), "")
        self.assertEqual(options.clean_text(""), "")


class FindOptionsTest(unittest.TestCase):
    def test_body_wins_over_comments(self):
        found = options.find_options(BODY, ("Options:\n1. other\n",))
        self.assertEqual(found, ("body", ["cache on disk", "cache in memory", "no cache"]))

    def test_block_in_a_comment_instead_of_the_body(self):
        found = options.find_options("Just do it.", (BODY,))
        self.assertEqual(found[0], "comment")
        self.assertEqual(found[1][1], "cache in memory")

    def test_no_block_anywhere_reads_none(self):
        self.assertIsNone(options.find_options("Just do it.", ("Me too.",)))
        self.assertIsNone(options.find_options("Just do it.", ()))


class ParseRefTest(unittest.TestCase):
    def test_entry_and_tracker_spellings(self):
        self.assertEqual(answer.parse_ref("demo#7"), ("demo", 7))
        self.assertEqual(answer.parse_ref("acme/demo#7"), ("acme/demo", 7))

    def test_bad_refs_are_usage_errors(self):
        for bad in ("demo", "demo#", "#7", "demo#0", "demo#x", "", None):
            with self.subTest(ref=bad):
                with self.assertRaises(answer.UsageError):
                    answer.parse_ref(bad)


class MarkerTest(unittest.TestCase):
    def test_marker_names_the_tracker_ticket(self):
        self.assertEqual(
            answer.marker_line(TRACKER_REPO, NUMBER),
            f"Maintainer answer on {TRACKER_REPO}#{NUMBER}",
        )

    def test_comment_carries_marker_option_and_note(self):
        body = answer.comment_body(
            marker=answer.marker_line(TRACKER_REPO, NUMBER),
            chosen="cache in memory",
            option=2,
            total=3,
            note="after lunch",
        )
        lines = body.splitlines()
        self.assertEqual(lines[0], f"Maintainer answer on {TRACKER_REPO}#{NUMBER}")
        self.assertIn("cache in memory", body)
        self.assertIn("after lunch", body)

    def test_message_only_comment_carries_the_text(self):
        body = answer.comment_body(marker="M", note="ship it")
        self.assertIn("ship it", body)
        self.assertEqual(body.splitlines()[0], "M")


class AnswerFlowTest(unittest.TestCase):
    def setUp(self):
        self.fake = fake_tracker()

    def do_answer(self, **over):
        params = {
            "repo": ENTRY,
            "tracker_repo": TRACKER_REPO,
            "number": NUMBER,
            "tracker": self.fake,
        }
        params.update(over)
        return answer.answer(**params)

    def test_option_answer_posts_marker_option_and_removes_label(self):
        result = self.do_answer(option=2)
        self.assertFalse(result.already)
        self.assertEqual(result.marker, f"Maintainer answer on {TRACKER_REPO}#{NUMBER}")
        kinds = [call[0] for call in self.fake.calls]
        self.assertEqual(kinds, ["item", "comments", "comment", "remove_label"])
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        lines = posted.splitlines()
        self.assertEqual(lines[0], f"Maintainer answer on {TRACKER_REPO}#{NUMBER}")
        self.assertIn("cache in memory", posted)
        self.assertEqual(
            self.fake.calls[-1], ("remove_label", TRACKER_REPO, NUMBER, "needs-decision")
        )

    def test_message_only_answer_carries_the_text(self):
        result = self.do_answer(message="hold one more day")
        self.assertFalse(result.already)
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertIn("hold one more day", posted)
        self.assertTrue(posted.splitlines()[0].startswith("Maintainer answer on"))

    def test_option_plus_note_carries_both(self):
        result = self.do_answer(option=1, message="disk is cheaper")
        self.assertFalse(result.already)
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertIn("cache on disk", posted)
        self.assertIn("disk is cheaper", posted)

    def test_retry_posts_once_and_replays_the_label(self):
        first = self.do_answer(option=2)
        calls = list(self.fake.calls)
        second = self.do_answer(option=2)
        self.assertFalse(first.already)
        self.assertTrue(second.already)
        self.assertEqual(first.marker, second.marker)
        replayed = [call[0] for call in self.fake.calls[len(calls) :]]
        self.assertEqual(replayed, ["item", "comments", "remove_label"])
        bodies = self.fake.posted_comments[(TRACKER_REPO, NUMBER)]
        self.assertEqual(len(bodies), 1)
        self.assertNotIn("needs-decision", self.fake.item(TRACKER_REPO, NUMBER).labels)

    def test_no_needs_decision_is_a_refusal(self):
        self.fake = fake_tracker(labels=("ready",))
        with self.assertRaises(answer.Refused):
            self.do_answer(option=1)

    def test_option_outside_the_block_is_a_usage_error(self):
        with self.assertRaises(answer.UsageError):
            self.do_answer(option=9)

    def test_option_with_no_block_names_the_block(self):
        self.fake = fake_tracker(body="Just do it.")
        with self.assertRaises(answer.UsageError) as ctx:
            self.do_answer(option=1)
        self.assertIn("Options:", str(ctx.exception))

    def test_empty_message_is_a_usage_error(self):
        with self.assertRaises(answer.UsageError):
            self.do_answer(message="   ")

    def test_neither_option_nor_message_is_a_usage_error(self):
        with self.assertRaises(answer.UsageError):
            self.do_answer()

    def test_retry_after_label_left_returns_already(self):
        self.do_answer(option=2)
        self.fake.by_key[(TRACKER_REPO, NUMBER)] = reading(
            repo=TRACKER_REPO,
            number=NUMBER,
            body=BODY,
            labels=("ready",),
            updated_at=1000.0,
        )
        second = self.do_answer(option=2)
        self.assertTrue(second.already)
        self.assertEqual(second.marker, f"Maintainer answer on {TRACKER_REPO}#{NUMBER}")
        bodies = self.fake.posted_comments[(TRACKER_REPO, NUMBER)]
        self.assertEqual(len(bodies), 1)

    def test_marker_wins_over_missing_label_without_reanswer(self):
        marker = answer.marker_line(TRACKER_REPO, NUMBER)
        self.fake = fake_tracker(labels=("ready",))
        self.fake.posted_comments[(TRACKER_REPO, NUMBER)] = [marker + "\n"]
        result = self.do_answer(option=1)
        self.assertTrue(result.already)
        replayed = [call[0] for call in self.fake.calls]
        self.assertEqual(replayed, ["item", "comments", "remove_label"])

    def test_marker_wins_over_risky_gate_without_confirm(self):
        self.fake = fake_tracker(labels=("ready", "needs-decision", "security"))
        marker = answer.marker_line(TRACKER_REPO, NUMBER)
        self.fake.posted_comments[(TRACKER_REPO, NUMBER)] = [marker + "\n"]
        result = self.do_answer(message="ship it")
        self.assertTrue(result.already)

    def test_tracker_outage_propagates(self):
        self.fake.item_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        with self.assertRaises(iface.TrackerError):
            self.do_answer(option=1)

    def test_comments_outage_propagates(self):
        self.fake.comments_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        with self.assertRaises(iface.TrackerError):
            self.do_answer(option=1)
        self.assertEqual(self.fake.posted_comments.get((TRACKER_REPO, NUMBER), []), [])

    def test_comment_outage_propagates(self):
        self.fake.comment_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        with self.assertRaises(iface.TrackerError):
            self.do_answer(option=1)

    def test_remove_label_outage_propagates(self):
        self.fake.remove_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        with self.assertRaises(iface.TrackerError):
            self.do_answer(option=1)

    def test_comment_orders_before_label_removal(self):
        self.do_answer(option=1)
        kinds = [call[0] for call in self.fake.calls]
        self.assertEqual(kinds, ["item", "comments", "comment", "remove_label"])

    def test_block_in_a_comment_answers(self):
        self.fake = fake_tracker(body="Just do it.")
        self.fake.posted_comments[(TRACKER_REPO, NUMBER)] = [BODY]
        result = self.do_answer(option=3)
        self.assertFalse(result.already)
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][-1]
        self.assertIn("no cache", posted)

    def test_hostile_text_rides_the_same_cleaner(self):
        result = self.do_answer(message="  hold\n\t one   more  day ")
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertIn("hold one more day", posted)
        self.assertFalse(result.already)


class RiskyLabelTest(unittest.TestCase):
    def test_risky_label_needs_confirm(self):
        fake = fake_tracker(labels=("ready", "needs-decision", "security"))
        with self.assertRaises(answer.UsageError) as ctx:
            answer.answer(
                repo=ENTRY,
                tracker_repo=TRACKER_REPO,
                number=NUMBER,
                message="ship it",
                tracker=fake,
            )
        self.assertIn("--confirm", str(ctx.exception))
        self.assertIn("security", str(ctx.exception))
        self.assertEqual(fake.posted_comments.get((TRACKER_REPO, NUMBER), []), [])

    def test_confirm_answers_a_risky_ticket(self):
        fake = fake_tracker(labels=("ready", "needs-decision", "public-interface"))
        result = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="ship it",
            confirm=True,
            tracker=fake,
        )
        self.assertFalse(result.already)

    def test_each_risky_label_gates(self):
        for label in ("security", "money", "public-interface"):
            with self.subTest(label=label):
                fake = fake_tracker(labels=("ready", "needs-decision", label))
                with self.assertRaises(answer.UsageError):
                    answer.answer(
                        repo=ENTRY,
                        tracker_repo=TRACKER_REPO,
                        number=NUMBER,
                        message="ship it",
                        tracker=fake,
                    )


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "demo"\ntracker.repo = "acme/demo"\n')
        self.fake = fake_tracker()
        here = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, here)

    def args(self, **over):
        base = {"ref": f"{ENTRY}#{NUMBER}", "option": None, "message": None, "confirm": False}
        base.update(over)
        return argparse.Namespace(**base)

    def run_answer(self, args):
        from korapy import trackers

        entry = trackers.RepoTracker(
            name=ENTRY,
            tracker_repo=TRACKER_REPO,
            operators=[],
            variant="labels",
            tracker=self.fake,
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = answercli.cmd_answer(
                args,
                tracker_factory=lambda root, names, git: ({ENTRY: entry}, None),
            )
        return code, out.getvalue(), err.getvalue()

    def test_option_answers_zero(self):
        code, out, _ = self.run_answer(self.args(option="2"))
        self.assertEqual(code, 0)
        self.assertIn("answered", out)

    def test_message_answers_zero(self):
        code, out, _ = self.run_answer(self.args(message="ship it"))
        self.assertEqual(code, 0)

    def test_both_together_answers_zero(self):
        code, _, _ = self.run_answer(self.args(option="1", message="disk is cheaper"))
        self.assertEqual(code, 0)

    def test_second_run_says_already(self):
        self.run_answer(self.args(option="2"))
        code, out, _ = self.run_answer(self.args(option="2"))
        self.assertEqual(code, 0)
        self.assertIn("already answered", out)

    def test_no_label_is_nothing_to_do(self):
        self.fake = fake_tracker(labels=("ready",))
        code, _, err = self.run_answer(self.args(option="2"))
        self.assertEqual(code, 1)
        self.assertIn("needs-decision", err)

    def test_bad_option_number_is_usage(self):
        code, _, _ = self.run_answer(self.args(option="9"))
        self.assertEqual(code, 4)

    def test_non_numeric_option_is_usage(self):
        code, _, _ = self.run_answer(self.args(option="two"))
        self.assertEqual(code, 4)

    def test_empty_message_is_usage(self):
        code, _, _ = self.run_answer(self.args(message="  "))
        self.assertEqual(code, 4)

    def test_neither_option_nor_message_is_usage(self):
        code, _, _ = self.run_answer(self.args())
        self.assertEqual(code, 4)

    def test_tracker_outage_is_unreachable(self):
        self.fake.item_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        code, _, _ = self.run_answer(self.args(option="1"))
        self.assertEqual(code, 3)

    def test_comments_outage_is_unreachable(self):
        self.fake.comments_errors[(TRACKER_REPO, NUMBER)] = iface.TrackerError("down")
        code, _, _ = self.run_answer(self.args(option="1"))
        self.assertEqual(code, 3)

    def test_bad_ref_is_usage(self):
        code, _, _ = self.run_answer(self.args(ref="demo"))
        self.assertEqual(code, 4)

    def test_risky_label_needs_confirm_flag(self):
        self.fake = fake_tracker(labels=("ready", "needs-decision", "money"))
        code, _, err = self.run_answer(self.args(message="ship it"))
        self.assertEqual(code, 4)
        self.assertIn("--confirm", err)
        code, _, _ = self.run_answer(self.args(message="ship it", confirm=True))
        self.assertEqual(code, 0)
