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

from korapy import answer, answercli, needsyou
from korapy import tracker as iface
from tests.test_tracker import FakeTracker, reading

TRACKER_REPO = "acme/demo"
ENTRY = "demo"
NUMBER = 7
BODY = "Pick one.\n\nOptions:\n1. cache on disk\n2. cache in memory (recommended)\n3. no cache\n"


def fake_tracker(body=BODY, labels=("ready", "needs-decision"), number=NUMBER, repo=TRACKER_REPO):
    item = reading(
        repo=repo,
        number=number,
        body=body,
        labels=labels,
        updated_at=1000.0,
    )
    return FakeTracker([item], labels=[(repo, labels)])


class SharedParserTest(unittest.TestCase):
    def test_answer_reads_the_snapshot_parser(self):
        parsed, problems = needsyou.parse_options(BODY)
        self.assertEqual(
            [entry["text"] for entry in parsed],
            ["cache on disk", "cache in memory", "no cache"],
        )
        self.assertEqual(problems, [])
        self.assertTrue(any(entry["recommended"] for entry in parsed))

    def test_shared_cleaner_strips_control_bytes(self):
        self.assertEqual(needsyou.clean_text("hold\x00 one\u202e more day"), "hold one more day")
        self.assertEqual(needsyou.clean_text(None), "")
        self.assertEqual(needsyou.clean_text(""), "")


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

    def test_hostile_text_rides_the_shared_cleaner(self):
        result = self.do_answer(message="hold\x00 one\u202e more day")
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertIn("hold one more day", posted)
        self.assertNotIn("\x00", posted)
        self.assertNotIn("\u202e", posted)
        self.assertFalse(result.already)

    def test_option_matches_the_written_number(self):
        self.fake = fake_tracker(body="Pick one.\n\nOptions:\n1. disk\n3. tape\n")
        with self.assertRaises(answer.UsageError):
            self.do_answer(option=2)
        result = self.do_answer(option=3)
        self.assertFalse(result.already)
        posted = self.fake.posted_comments[(TRACKER_REPO, NUMBER)][-1]
        self.assertIn("tape", posted)


class DiscussTest(unittest.TestCase):
    def test_question_marker_names_the_ticket(self):
        self.assertEqual(
            answer.question_marker_line(TRACKER_REPO, NUMBER),
            f"Maintainer question on {TRACKER_REPO}#{NUMBER}",
        )

    def test_discuss_posts_question_and_keeps_the_label(self):
        fake = fake_tracker()
        result = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="what about Friday?",
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(result.already)
        self.assertEqual(result.marker, f"Maintainer question on {TRACKER_REPO}#{NUMBER}")
        posted = fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertEqual(posted.splitlines()[0], result.marker)
        self.assertIn("what about Friday?", posted)
        kinds = [call[0] for call in fake.calls]
        self.assertEqual(kinds, ["item", "comments", "comment"])
        self.assertIn("needs-decision", fake.item(TRACKER_REPO, NUMBER).labels)

    def test_discuss_without_text_posts_the_marker_only(self):
        fake = fake_tracker()
        result = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(result.already)
        posted = fake.posted_comments[(TRACKER_REPO, NUMBER)][0]
        self.assertEqual(posted.splitlines()[0], f"Maintainer question on {TRACKER_REPO}#{NUMBER}")

    def test_discuss_retry_posts_once_and_keeps_the_label(self):
        fake = fake_tracker()
        first = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="still open?",
            discuss=True,
            tracker=fake,
        )
        second = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="still open?",
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(first.already)
        self.assertTrue(second.already)
        self.assertEqual(first.marker, second.marker)
        self.assertEqual(len(fake.posted_comments[(TRACKER_REPO, NUMBER)]), 1)
        self.assertIn("needs-decision", fake.item(TRACKER_REPO, NUMBER).labels)

    def test_second_question_posts_after_the_first_is_answered(self):
        fake = fake_tracker()
        asked = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="first question",
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(asked.already)
        answered = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            option=1,
            tracker=fake,
        )
        self.assertFalse(answered.already)
        # The ticket waits again on a new decision round.
        current = fake.by_key[(TRACKER_REPO, NUMBER)]
        fake.by_key[(TRACKER_REPO, NUMBER)] = current._replace(
            labels=tuple(current.labels) + ("needs-decision",)
        )
        again = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="second question",
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(again.already)
        self.assertEqual(
            len(fake.posted_comments[(TRACKER_REPO, NUMBER)]),
            3,
            "question, answer, then the new question all post",
        )
        retry = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="second question",
            discuss=True,
            tracker=fake,
        )
        self.assertTrue(retry.already)
        self.assertEqual(
            len(fake.posted_comments[(TRACKER_REPO, NUMBER)]),
            3,
            "repeating the open question posts nothing more",
        )

    def test_open_question_says_plainly_that_it_is_open(self):
        fake = fake_tracker()
        for _ in range(2):
            result = answer.answer(
                repo=ENTRY,
                tracker_repo=TRACKER_REPO,
                number=NUMBER,
                message="still open?",
                discuss=True,
                tracker=fake,
            )
        self.assertTrue(result.already)
        self.assertEqual(len(fake.posted_comments[(TRACKER_REPO, NUMBER)]), 1)

    def test_answer_and_question_markers_do_not_cover_each_other(self):
        fake = fake_tracker()
        asked = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            message="a question",
            discuss=True,
            tracker=fake,
        )
        self.assertFalse(asked.already)
        answered = answer.answer(
            repo=ENTRY,
            tracker_repo=TRACKER_REPO,
            number=NUMBER,
            option=1,
            tracker=fake,
        )
        self.assertFalse(answered.already)
        self.assertEqual(len(fake.posted_comments[(TRACKER_REPO, NUMBER)]), 2)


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
        base = {
            "ref": f"{ENTRY}#{NUMBER}",
            "option": None,
            "message": None,
            "confirm": False,
            "discuss": False,
            "root": None,
        }
        base.update(over)
        return argparse.Namespace(**base)

    def run_answer(self, args, direct=None):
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
                tracker_factory=lambda root, names, git, priority=None: ({ENTRY: entry}, None),
                direct_tracker=(lambda: direct) if direct is not None else None,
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

    def test_discuss_posts_without_removing_the_label(self):
        code, out, _ = self.run_answer(self.args(message="a question", discuss=True))
        self.assertEqual(code, 0)
        self.assertIn("asked", out)
        self.assertIn("needs-decision", self.fake.item(TRACKER_REPO, NUMBER).labels)
        code, out, _ = self.run_answer(self.args(message="a question", discuss=True))
        self.assertEqual(code, 0)
        self.assertIn("already asked", out)
        self.assertIn("still open", out)

    def test_discuss_without_text_is_allowed(self):
        code, out, _ = self.run_answer(self.args(discuss=True))
        self.assertEqual(code, 0)
        self.assertIn("asked", out)

    def test_unconfigured_tracker_spelling_answers_direct(self):
        other = fake_tracker(repo="other/repo")
        code, out, _ = self.run_answer(
            self.args(ref=f"other/repo#{NUMBER}", option="2"), direct=other
        )
        self.assertEqual(code, 0)
        self.assertIn(f"answered other/repo#{NUMBER}", out)
        posted = other.posted_comments[("other/repo", NUMBER)][0]
        self.assertEqual(posted.splitlines()[0], f"Maintainer answer on other/repo#{NUMBER}")
        self.assertNotIn("needs-decision", other.item("other/repo", NUMBER).labels)
        # Answering twice posts once and says so.
        code, out, _ = self.run_answer(
            self.args(ref=f"other/repo#{NUMBER}", option="2"), direct=other
        )
        self.assertEqual(code, 0)
        self.assertIn("already answered", out)
        self.assertEqual(len(other.posted_comments[("other/repo", NUMBER)]), 1)

    def test_unconfigured_short_name_stays_unresolvable(self):
        code, _, err = self.run_answer(self.args(ref=f"planning#{NUMBER}", option="2"))
        self.assertEqual(code, 4)
        self.assertIn("unknown repo", err)

    def test_unconfigured_write_refused_is_unreachable(self):
        other = fake_tracker(repo="other/repo")
        other.comment_errors[("other/repo", NUMBER)] = iface.TrackerError("down")
        code, _, err = self.run_answer(
            self.args(ref=f"other/repo#{NUMBER}", message="hold on"), direct=other
        )
        self.assertEqual(code, 3)
        self.assertIn("unreachable", err)

    def test_risky_label_needs_confirm_flag(self):
        self.fake = fake_tracker(labels=("ready", "needs-decision", "money"))
        code, _, err = self.run_answer(self.args(message="ship it"))
        self.assertEqual(code, 4)
        self.assertIn("--confirm", err)
        code, _, _ = self.run_answer(self.args(message="ship it", confirm=True))
        self.assertEqual(code, 0)

    def test_answer_builds_verb_trackers_on_the_agent_share(self):
        import io

        from contextlib import redirect_stdout
        from korapy import trackers
        from korapy.github import gh

        seen = {}
        entry = trackers.RepoTracker(
            name=ENTRY,
            tracker_repo=TRACKER_REPO,
            operators=[],
            variant="labels",
            tracker=self.fake,
        )

        def factory(root, names, git, **kwargs):
            seen.update(kwargs)
            return ({ENTRY: entry}, None)

        out = io.StringIO()
        with redirect_stdout(out):
            code = answercli.cmd_answer(self.args(option="1"), tracker_factory=factory)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)

    def test_root_flag_answers_from_a_directory_without_korapy_toml(self):
        bare = tempfile.TemporaryDirectory()
        self.addCleanup(bare.cleanup)
        here = os.getcwd()
        os.chdir(bare.name)
        self.addCleanup(os.chdir, here)
        code, out, _ = self.run_answer(self.args(option="2", root=self.root))
        self.assertEqual(code, 0)
        self.assertIn("answered", out)

    def test_root_flag_without_korapy_toml_is_usage(self):
        bare = tempfile.TemporaryDirectory()
        self.addCleanup(bare.cleanup)
        code, _, err = self.run_answer(self.args(option="2", root=bare.name))
        self.assertEqual(code, 4)
        self.assertIn("--root", err)

    def test_no_ops_root_upward_is_usage(self):
        bare = tempfile.TemporaryDirectory()
        self.addCleanup(bare.cleanup)
        here = os.getcwd()
        os.chdir(bare.name)
        self.addCleanup(os.chdir, here)
        code, _, err = self.run_answer(self.args(option="2"))
        self.assertEqual(code, 4)
        self.assertIn("needs an ops root", err)
