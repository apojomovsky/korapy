"""Send-back resumes with the findings (docs/22, ticket 2).

A blocking review (or a red CI) sends the ticket back with exactly one
fix round: the resume message carries the verdict plus the finding
lines, built by one renderer beside `prompts.review_record_command`,
and the `fix_rounds` counter moves reset-then-increment on (observed
head, event) in the same pure step. A pending checks read never
resumes. A decision-cleared resume after a refused merge carries the
recorded refusal cause plus the decision text and still counts
against `fix_rounds`. A session-reuse resume consumes no budget unit
while a fresh-launch fallback consumes one. Tests use plain data and
recording fakes at the existing seams: no `gh`, no network, no real
state dir, no live unit.
"""

import unittest

from korapy import drive, pipeline, prompts
from korapy import launch


REPO = "app"
NUMBER = 7
SHA_A = "a" * 40
SHA_B = "b" * 40
MAX_FIX = 3


def block_record(commit=SHA_A):
    return {
        "verdict": "block",
        "reviewer": "reviewer-1",
        "author": "worker-1",
        "commit": commit,
        "findings": [
            {"severity": "high", "text": "data loss when the row is empty"},
            {"severity": "normal", "text": "missing test for the empty row"},
        ],
    }


class FakeResume:
    """A `launch.resume` double: records messages, plays a failure."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, repo, number, message):
        self.calls.append((repo, number, message))
        if self.error is not None:
            raise self.error
        return f"resumed-{number}"


class FakeLaunch:
    """A fresh-launch double for the resume fallback."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, repo, number, message):
        self.calls.append((repo, number, message))
        if self.error is not None:
            raise self.error
        return f"launched-{number}"


def sendback(stage, event, resume, launcher, **fields):
    """`drive.sendback_fix_round` with test defaults."""
    values = {
        "stored_head": SHA_A,
        "stored_rounds": 0,
        "observed_head": SHA_A,
        "max_fix_rounds": MAX_FIX,
        "resume_fn": resume,
        "launch_fn": launcher,
        "stamps": (),
        "now": 2000.0,
    }
    values.update(fields)
    return drive.sendback_fix_round(REPO, NUMBER, stage, event, **values)


class SendbackMessageTest(unittest.TestCase):
    def test_a_block_verdict_carries_the_verdict_and_every_finding(self):
        message = prompts.sendback_message(
            REPO, NUMBER, verdict="block", findings=block_record()["findings"]
        )
        self.assertIn(f"{REPO}#{NUMBER}", message)
        self.assertIn("block", message)
        self.assertIn("high", message)
        self.assertIn("data loss when the row is empty", message)
        self.assertIn("normal", message)
        self.assertIn("missing test for the empty row", message)

    def test_a_red_ci_message_carries_the_failing_check_names(self):
        message = prompts.sendback_message(
            REPO, NUMBER, verdict="approve", failing_checks=("lint", "unit-tests")
        )
        self.assertIn("lint", message)
        self.assertIn("unit-tests", message)

    def test_a_decision_clearance_carries_the_cause_and_the_decision(self):
        message = prompts.sendback_message(
            REPO,
            NUMBER,
            verdict="approve",
            refusal_cause="head moved past the approved commit",
            decision_text="the move was a rebase, try again",
        )
        self.assertIn("head moved past the approved commit", message)
        self.assertIn("the move was a rebase, try again", message)

    def test_an_empty_message_is_refused_instead_of_resumed_empty(self):
        with self.assertRaises(ValueError):
            prompts.sendback_message(REPO, NUMBER)

    def test_a_bare_string_finding_reads_as_one_line(self):
        message = prompts.sendback_message(REPO, NUMBER, findings="see thread")
        self.assertIn("see thread", message)
        self.assertEqual(message.count("\n- "), 1)

    def test_bare_string_failing_checks_read_as_one_name(self):
        message = prompts.sendback_message(REPO, NUMBER, failing_checks="lint")
        self.assertIn("- lint", message)
        self.assertNotIn("- l\n", message)

    def test_a_bare_dict_finding_reads_as_one_line(self):
        message = prompts.sendback_message(
            REPO, NUMBER, verdict="block", findings={"severity": "high", "text": "fix me"}
        )
        self.assertIn("- [high] fix me", message)
        self.assertEqual(message.count("\n- "), 1)

    def test_empty_bare_findings_still_raise(self):
        with self.assertRaises(ValueError):
            prompts.sendback_message(REPO, NUMBER, findings={})
        with self.assertRaises(ValueError):
            prompts.sendback_message(REPO, NUMBER, findings="")
        with self.assertRaises(ValueError):
            prompts.sendback_message(REPO, NUMBER, findings="  ")

    def test_blank_sequence_findings_still_raise(self):
        for findings in (
            ("",),
            ("  ",),
            ({},),
            ("", {}),
            ("  ", {"severity": " "}),
            (None,),
            ({"severity": 5},),
        ):
            with self.subTest(findings=findings):
                with self.assertRaises(ValueError):
                    prompts.sendback_message(REPO, NUMBER, findings=findings)

    def test_blank_entries_are_skipped_beside_real_content(self):
        message = prompts.sendback_message(
            REPO,
            NUMBER,
            findings=["see thread", "", "  ", None, {}, {"severity": "high", "text": "  "}],
        )
        self.assertIn("see thread", message)
        self.assertEqual(message.count("\n- "), 1)


class AdvanceCountedTest(unittest.TestCase):
    def test_a_fix_round_on_the_same_head_increments(self):
        stage, action, rounds, limited = pipeline.advance_counted(
            "in_review",
            "record_block",
            stored_head=SHA_A,
            stored_rounds=1,
            observed_head=SHA_A,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual((stage, action), ("sent_back", "request_fix_round"))
        self.assertEqual(rounds, 2)
        self.assertFalse(limited)

    def test_a_new_head_resets_before_the_increment(self):
        stage, action, rounds, limited = pipeline.advance_counted(
            "in_review",
            "record_block",
            stored_head=SHA_A,
            stored_rounds=2,
            observed_head=SHA_B,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual((stage, action), ("sent_back", "request_fix_round"))
        self.assertEqual(rounds, 1)
        self.assertFalse(limited)

    def test_a_round_past_the_limit_fires_on_the_same_head(self):
        _stage, _action, rounds, limited = pipeline.advance_counted(
            "sent_back",
            "record_block",
            stored_head=SHA_A,
            stored_rounds=MAX_FIX,
            observed_head=SHA_A,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual(rounds, MAX_FIX + 1)
        self.assertTrue(limited)

    def test_a_non_fix_event_keeps_the_count_on_the_same_head(self):
        stage, action, rounds, limited = pipeline.advance_counted(
            "sent_back",
            "worker_finished",
            stored_head=SHA_A,
            stored_rounds=1,
            observed_head=SHA_A,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual((stage, action), ("in_review", "request_review"))
        self.assertEqual(rounds, 1)
        self.assertFalse(limited)

    def test_a_non_fix_event_on_a_new_head_resets_without_increment(self):
        _stage, _action, rounds, _limited = pipeline.advance_counted(
            "sent_back",
            "worker_finished",
            stored_head=SHA_A,
            stored_rounds=2,
            observed_head=SHA_B,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual(rounds, 0)

    def test_bad_counts_and_impossible_events_raise(self):
        with self.assertRaises(ValueError):
            pipeline.advance_counted(
                "in_review",
                "record_block",
                stored_head=SHA_A,
                stored_rounds=-1,
                observed_head=SHA_A,
                max_fix_rounds=MAX_FIX,
            )
        with self.assertRaises(ValueError):
            pipeline.advance_counted(
                "in_review",
                "record_block",
                stored_head=SHA_A,
                stored_rounds=0,
                observed_head=SHA_A,
                max_fix_rounds=0,
            )
        with self.assertRaises(ValueError):
            pipeline.advance_counted(
                "working",
                "record_block",
                stored_head=SHA_A,
                stored_rounds=0,
                observed_head=SHA_A,
                max_fix_rounds=MAX_FIX,
            )


class SendbackFixRoundTest(unittest.TestCase):
    def test_a_block_verdict_resumes_once_with_the_findings_text(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual(launcher.calls, [])
        _repo, _number, message = resume.calls[0]
        self.assertIn("block", message)
        self.assertIn("data loss when the row is empty", message)
        self.assertEqual(result.message, message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))
        self.assertFalse(result.limit_fired)
        self.assertEqual(result.stamps, ())

    def test_a_red_ci_resumes_with_the_failing_check_names(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "verdict_ready",
            "checks_red",
            resume,
            launcher,
            record={"verdict": "approve", "findings": []},
            failing_checks=("lint", "unit-tests"),
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        _repo, _number, message = resume.calls[0]
        self.assertIn("lint", message)
        self.assertIn("unit-tests", message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_pending_checks_never_resume(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("verdict_ready", None, resume, launcher)
        self.assertEqual(result.outcome, "noop")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual((result.stage, result.rounds), ("verdict_ready", 0))

    def test_a_non_fix_event_never_resumes(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_approve",
            resume,
            launcher,
            record={"verdict": "approve", "findings": []},
        )
        self.assertEqual(result.outcome, "noop")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.stage, "verdict_ready")

    def test_a_decision_cleared_resume_carries_the_cause_and_counts(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "stuck",
            "decision_cleared",
            resume,
            launcher,
            record={"verdict": "approve", "findings": []},
            refusal_cause="head moved past the approved commit",
            decision_text="the move was a rebase, try again",
            stored_rounds=2,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        _repo, _number, message = resume.calls[0]
        self.assertIn("head moved past the approved commit", message)
        self.assertIn("the move was a rebase, try again", message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 3))

    def test_a_head_change_racing_a_send_back_counts_exactly_once(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "sent_back",
            "record_block",
            resume,
            launcher,
            record=block_record(commit=SHA_B),
            stored_head=SHA_A,
            stored_rounds=MAX_FIX,
            observed_head=SHA_B,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(result.rounds, 1)
        self.assertFalse(result.limit_fired)

    def test_a_session_reuse_resume_consumes_no_budget_unit(self):
        resume, launcher = FakeResume(), FakeLaunch()
        stamps = (1000.0,)
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            stamps=stamps,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.stamps, stamps)

    def test_a_fresh_launch_fallback_consumes_one_budget_unit(self):
        resume = FakeResume(error=launch.LaunchError("no worker session to resume"))
        launcher = FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "launched")
        self.assertEqual(len(launcher.calls), 1)
        _repo, _number, message = launcher.calls[0]
        self.assertIn("data loss when the row is empty", message)
        self.assertEqual(len(result.stamps), 1)

    def test_a_held_ticket_is_refused_without_a_fresh_launch(self):
        resume = FakeResume(error=launch.HeldError("ticket is held"))
        launcher = FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.stamps, ())

    def test_a_full_host_is_refused_without_a_fresh_launch(self):
        resume = FakeResume(error=launch.CapFull("no free slot (try later)"))
        launcher = FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.stamps, ())
        self.assertIn("no free slot", result.reason)

    def test_a_blank_seam_error_still_names_its_class(self):
        resume = FakeResume(error=RuntimeError(""))
        launcher = FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.reason, "RuntimeError")

    def test_an_empty_payload_is_refused_without_calling_a_seam(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "verdict_ready",
            "checks_red",
            resume,
            launcher,
            record={"verdict": "", "findings": []},
            failing_checks=(),
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.message, "")
        self.assertTrue(result.reason)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_a_block_event_with_no_record_is_refused_without_a_seam(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=None)
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.message, "")
        self.assertTrue(result.reason)

    def test_an_unusable_counter_is_refused_without_calling_a_seam(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            stored_rounds=-1,
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.message, "")
        self.assertIn("unusable stored fix_rounds -1", result.reason)

    def test_an_impossible_event_is_refused_without_calling_a_seam(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("working", "record_block", resume, launcher, record=block_record())
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.message, "")
        self.assertIn("impossible pipeline event", result.reason)

    def test_an_unusable_max_and_unknown_stage_are_refused_without_a_seam(self):
        for stage, event, fields, reason in (
            ("in_review", "record_block", {"max_fix_rounds": 0}, "unusable max_fix_rounds"),
            ("bogus", "record_block", {}, "unknown pipeline stage"),
        ):
            with self.subTest(stage=stage, fields=fields):
                resume, launcher = FakeResume(), FakeLaunch()
                result = sendback(stage, event, resume, launcher, record=block_record(), **fields)
                self.assertEqual(result.outcome, "refused")
                self.assertEqual(resume.calls, [])
                self.assertEqual(launcher.calls, [])
                self.assertEqual(result.message, "")
                self.assertIn(reason, result.reason)

    def test_a_spent_budget_is_refused_without_a_fresh_launch(self):
        resume = FakeResume(error=launch.LaunchError("no worker session to resume"))
        launcher = FakeLaunch()
        stamps = (1900.0, 1950.0, 1990.0)
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            stamps=stamps,
            now=2000.0,
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(launcher.calls, [])
        self.assertEqual(result.stamps, stamps)


def mixed_record(commit=SHA_A):
    return {
        "verdict": "block",
        "reviewer": "reviewer-1",
        "author": "worker-1",
        "commit": commit,
        "findings": [
            {"severity": "normal", "text": "missing test for the empty row"},
            {
                "severity": "normal",
                "text": "confirm the p99 later",
                "verdict": "unfixable",
            },
        ],
    }


def unfixable_record(commit=SHA_A, verdict="approve-with-findings"):
    return {
        "verdict": verdict,
        "reviewer": "reviewer-1",
        "author": "worker-1",
        "commit": commit,
        "findings": [
            {
                "severity": "normal",
                "text": "confirm the p99 later",
                "verdict": "unfixable",
            },
        ],
    }


class UnfixableSendbackTest(unittest.TestCase):
    def test_an_unfixable_finding_is_filed_not_sent_back(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=mixed_record())
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        _repo, _number, message = resume.calls[0]
        self.assertIn("missing test for the empty row", message)
        self.assertNotIn("confirm the p99 later", message)
        self.assertEqual(
            result.followups,
            (
                {
                    "severity": "normal",
                    "text": "confirm the p99 later",
                    "verdict": "unfixable",
                },
            ),
        )
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_only_unfixable_findings_ship_without_a_round(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback("in_review", "record_block", resume, launcher, record=unfixable_record())
        self.assertEqual(result.outcome, "noop")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual(result.rounds, 0)
        self.assertEqual(len(result.followups), 1)

    def test_a_block_with_only_unfixable_findings_raises_attention(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=unfixable_record(verdict="block"),
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual(result.rounds, 0)
        self.assertIn("attention", result.reason)
        self.assertEqual(len(result.followups), 1)

    def test_a_block_with_no_findings_raises_attention(self):
        resume, launcher = FakeResume(), FakeLaunch()
        record = dict(block_record(), findings=[])
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=record,
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual(result.rounds, 0)
        self.assertIn("attention", result.reason)
        self.assertEqual(result.followups, ())

    def test_a_first_repeat_still_resumes_a_second_round(self):
        resume, launcher = FakeResume(), FakeLaunch()
        previous = [{"severity": "normal", "text": "missing test for the empty row"}]
        record = dict(
            block_record(),
            findings=[{"severity": "normal", "text": "missing test for the empty row"}],
        )
        result = sendback(
            "sent_back",
            "record_block",
            resume,
            launcher,
            record=record,
            previous_findings=previous,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_a_repeat_after_a_changed_ask_still_resumes(self):
        resume, launcher = FakeResume(), FakeLaunch()
        earlier = [{"severity": "normal", "text": "missing test for the merged row"}]
        previous = [{"severity": "normal", "text": "missing test for the empty row"}]
        record = dict(
            block_record(),
            findings=[{"severity": "normal", "text": "missing test for the empty row"}],
        )
        result = sendback(
            "sent_back",
            "record_block",
            resume,
            launcher,
            record=record,
            previous_findings=previous,
            earlier_findings=earlier,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_a_twice_repeated_unchanged_finding_raises_attention(self):
        resume, launcher = FakeResume(), FakeLaunch()
        ask = [{"severity": "normal", "text": "missing test for the empty row"}]
        record = dict(
            block_record(),
            findings=[{"severity": "normal", "text": "missing test for the empty row"}],
        )
        result = sendback(
            "sent_back",
            "record_block",
            resume,
            launcher,
            record=record,
            previous_findings=ask,
            earlier_findings=ask,
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual((result.stage, result.action), ("sent_back", "none"))
        self.assertEqual(result.rounds, 0)
        self.assertIn("attention", result.reason)

    def test_changed_findings_after_a_sendback_resume_again(self):
        resume, launcher = FakeResume(), FakeLaunch()
        previous = [{"severity": "normal", "text": "missing test for the empty row"}]
        record = dict(
            block_record(),
            findings=[{"severity": "normal", "text": "missing test for the merged row"}],
        )
        result = sendback(
            "sent_back",
            "record_block",
            resume,
            launcher,
            record=record,
            previous_findings=previous,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual(result.rounds, 1)

    def test_a_normal_finding_still_takes_a_round(self):
        resume, launcher = FakeResume(), FakeLaunch()
        record = {
            "verdict": "approve-with-findings",
            "reviewer": "reviewer-1",
            "author": "worker-1",
            "commit": SHA_A,
            "findings": [{"severity": "normal", "text": "missing test for the empty row"}],
        }
        result = sendback("in_review", "record_block", resume, launcher, record=record)
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(len(resume.calls), 1)
        _repo, _number, message = resume.calls[0]
        self.assertIn("missing test for the empty row", message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))
        self.assertEqual(result.followups, ())


if __name__ == "__main__":
    unittest.main()
