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

import io
import tempfile
import unittest
from types import SimpleNamespace

from korapy import board, drive, pipeline, prompts
from korapy import launch
from korapy import tracker as iface
from korapy.eligibility import LinkedPull
from tests.test_tracker import FakeTracker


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

    def test_a_green_head_forgives_prior_red_rounds(self):
        stage, action, rounds, limited = pipeline.advance_counted(
            "verdict_ready",
            "checks_green",
            stored_head=SHA_A,
            stored_rounds=2,
            observed_head=SHA_B,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual((stage, action), ("merging", "request_merge"))
        self.assertEqual(rounds, 0)
        self.assertFalse(limited)

    def test_a_fix_round_at_a_new_head_counts_only_itself(self):
        stage, action, rounds, limited = pipeline.advance_counted(
            "verdict_ready",
            "checks_red",
            stored_head=SHA_A,
            stored_rounds=2,
            observed_head=SHA_B,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual((stage, action), ("sent_back", "request_fix_round"))
        self.assertEqual(rounds, 1)
        self.assertFalse(limited)

    def test_same_head_reds_keep_counting_toward_the_limit(self):
        _stage, _action, rounds, limited = pipeline.advance_counted(
            "verdict_ready",
            "checks_red",
            stored_head=SHA_A,
            stored_rounds=MAX_FIX,
            observed_head=SHA_A,
            max_fix_rounds=MAX_FIX,
        )
        self.assertEqual(rounds, MAX_FIX + 1)
        self.assertTrue(limited)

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


class FakeFollowups:
    """A follow-up filing double keyed by ticket and head."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, repo, number, head, finding):
        if self.error is not None:
            raise self.error
        self.calls.append((repo, number, head, finding))
        return f"followup-{len(self.calls)}"


class SendbackSettlementTest(unittest.TestCase):
    """The loop's caller for send-back outcomes (docs/22, section 2).

    `drive.pipeline_sendback_step` reads the stored pipeline row,
    threads the last two delivered asks into the dispatch, files a
    `record_block`'s unfixable findings before dispatching (a free
    push-notice pass files nothing until the findings pass), routes an
    `attention` outcome to `stuck` with the `needs-decision` label,
    and persists any other executed outcome. Fakes only: a temporary
    board store, an in-memory tracker, recording resume, launch and
    filing doubles. No `gh`, no network, no real state dir.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-sendback-step-")
        self.addCleanup(self.tmp.cleanup)
        self.store = board.open_store(f"{self.tmp.name}/board.sqlite")
        self.addCleanup(self.store.close)

    def seed(self, stage="in_review", rounds=0):
        self.store.pipeline_set(REPO, NUMBER, stage, now=1000.0, fix_rounds=rounds)

    def settle(self, event, record, history, filed, tracker, resume, launcher, **fields):
        out, err = io.StringIO(), io.StringIO()
        events = []
        params = {
            "now": 2000.0,
            "stored_head": SHA_A,
            "observed_head": SHA_A,
            "max_fix_rounds": MAX_FIX,
            "resume_fn": resume,
            "launch_fn": launcher,
            "ask_history": history,
            "file_followup": filed,
            "tracker": tracker,
            "out": out,
            "err": err,
            "events": events,
        }
        params.update(fields)
        result = drive.pipeline_sendback_step(
            self.store, REPO, NUMBER, event=event, record=record, **params
        )
        return result, out.getvalue(), err.getvalue(), events

    def labels(self, tracker):
        return [call[3] for call in tracker.calls if call[0] == "add_label"]

    def test_an_unfixable_block_routes_attention_to_stuck_and_files(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        result, _, err, events = self.settle(
            "record_block",
            unfixable_record(verdict="block"),
            history,
            filed,
            tracker,
            resume,
            launcher,
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual((result.stage, result.action), ("stuck", "flag_stuck"))
        self.assertIn(iface.NEEDS_DECISION, self.labels(tracker))
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], SHA_A)
        self.assertEqual(
            filed.calls,
            [
                (
                    REPO,
                    NUMBER,
                    SHA_A,
                    {
                        "severity": "normal",
                        "text": "confirm the p99 later",
                        "verdict": "unfixable",
                    },
                )
            ],
        )
        self.assertEqual(history, {})
        self.assertEqual((resume.calls, launcher.calls), ([], []))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "sendback_attention")
        self.assertEqual(events[0]["ticket"], f"{REPO}#{NUMBER}")
        self.assertEqual(events[0]["followups"], 1)
        self.assertIn("moved to stuck", err)

    def limit_hit(self, **fields):
        self.seed("sent_back", rounds=MAX_FIX)
        resume, launcher = FakeResume(), FakeLaunch()
        result, _, _, _ = self.settle(
            "limit_fired",
            None,
            {},
            FakeFollowups(),
            FakeTracker(),
            resume,
            launcher,
            **fields,
        )
        self.assertEqual((resume.calls, launcher.calls), ([], []))
        return result

    def test_the_limit_move_records_the_head_it_stopped_at(self):
        result = self.limit_hit()
        self.assertEqual((result.stage, result.action), ("stuck", "flag_stuck"))
        row = self.store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], SHA_A)

    def test_a_limit_move_without_an_observed_head_records_none(self):
        result = self.limit_hit(observed_head=None)
        self.assertEqual(result.stage, "stuck")
        row = self.store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertIsNone(row["stuck_head"])

    def test_a_headless_limit_move_adopts_a_baseline_then_releases_on_a_new_green_head(self):
        self.limit_hit(observed_head=None)
        pulls = {(REPO, NUMBER): (LinkedPull(number=9, state="open"),)}

        def sweep(head):
            read = SimpleNamespace(head_sha=head, checks_state="passing")
            return drive.stuck_pipeline_sweep(
                self.store,
                pulls,
                pr_for=lambda repo, number: read,
                max_calls=5,
                now=3000.0,
            )

        first = sweep(SHA_A)
        self.assertEqual(first["released"], [])
        row = self.store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual((row["stage"], row["stuck_head"]), ("stuck", SHA_A))
        self.assertEqual(sweep(SHA_A)["released"], [])
        later = sweep(SHA_B)
        self.assertEqual(later["released"], [(REPO, NUMBER)])
        row = self.store.pipeline_get(REPO, NUMBER)
        assert row is not None
        self.assertEqual(row["stage"], "sent_back")
        self.assertEqual(row["fix_rounds"], 0)

    def test_a_third_identical_delivery_routes_attention_to_stuck(self):
        self.seed("sent_back")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        ask = [{"severity": "normal", "text": "missing test for the empty row"}]
        record = dict(block_record(), findings=[dict(ask[0])])
        first, _, _, _ = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(first.outcome, "resumed")
        self.assertEqual(history, {(REPO, NUMBER): {"previous": ask, "earlier": []}})
        second, _, _, _ = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(second.outcome, "resumed")
        self.assertEqual(history, {(REPO, NUMBER): {"previous": ask, "earlier": ask}})
        result, _, err, events = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual((result.stage, result.action), ("stuck", "flag_stuck"))
        self.assertIn(iface.NEEDS_DECISION, self.labels(tracker))
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["stage"], "stuck")
        self.assertEqual(row["stuck_head"], SHA_A)
        self.assertEqual(len(resume.calls), 2)
        self.assertEqual(launcher.calls, [])
        self.assertEqual(len(events), 1)
        self.assertIn("moved to stuck", err)

    def test_a_normal_finding_resumes_and_threads_the_ask(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = {
            "verdict": "approve-with-findings",
            "reviewer": "reviewer-1",
            "author": "worker-1",
            "commit": SHA_A,
            "findings": [{"severity": "normal", "text": "missing test for the empty row"}],
        }
        result, _, _, events = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))
        self.assertEqual(
            history,
            {
                (REPO, NUMBER): {
                    "previous": [{"severity": "normal", "text": "missing test for the empty row"}],
                    "earlier": [],
                }
            },
        )
        self.assertEqual(filed.calls, [])
        self.assertEqual(tracker.calls, [])
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row["stage"], row["fix_rounds"]), ("sent_back", 1))
        self.assertEqual(events, [])

    def test_an_unfixable_only_approval_files_and_keeps_the_stage(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        result, _, _, events = self.settle(
            "record_block",
            unfixable_record(),
            history,
            filed,
            tracker,
            resume,
            launcher,
        )
        self.assertEqual(result.outcome, "noop")
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual(len(filed.calls), 1)
        self.assertEqual(filed.calls[0][:3], (REPO, NUMBER, SHA_A))
        self.assertEqual(tracker.calls, [])
        self.assertEqual(history, {})
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(
            (row["stage"], row["fix_rounds"], row["updated_at"]), ("in_review", 0, 1000.0)
        )
        self.assertEqual(events, [])

    def test_a_refused_step_writes_nothing_anywhere(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        result, _, _, events = self.settle(
            "checks_red", block_record(), history, filed, tracker, resume, launcher
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual(tracker.calls, [])
        self.assertEqual(filed.calls, [])
        self.assertEqual(history, {})
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(
            (row["stage"], row["fix_rounds"], row["updated_at"]), ("in_review", 0, 1000.0)
        )
        self.assertEqual(events, [])

    def test_attention_without_a_tracker_keeps_the_stage(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed = {}, FakeFollowups()
        result, _, err, events = self.settle(
            "record_block",
            unfixable_record(verdict="block"),
            history,
            filed,
            None,
            resume,
            launcher,
        )
        self.assertEqual(result.outcome, "attention")
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual(len(filed.calls), 1)
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(
            (row["stage"], row["fix_rounds"], row["updated_at"]), ("in_review", 0, 1000.0)
        )
        self.assertEqual(events, [])
        self.assertIn("no tracker", err)

    def test_a_filing_failure_refuses_before_any_resume(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history = {}
        filed = FakeFollowups(error=RuntimeError("boom"))
        tracker = FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, err, events = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual((result.stage, result.action), ("in_review", "none"))
        self.assertEqual((resume.calls, launcher.calls), ([], []))
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(
            (row["stage"], row["fix_rounds"], row["updated_at"]), ("in_review", 0, 1000.0)
        )
        self.assertEqual(tracker.calls, [])
        self.assertEqual(history, {})
        self.assertEqual(events, [])
        self.assertIn("follow-up filing failed", err)

    def test_a_mixed_record_files_before_it_resumes(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, _, events = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(
            filed.calls,
            [
                (
                    REPO,
                    NUMBER,
                    SHA_A,
                    {
                        "severity": "normal",
                        "text": "confirm the p99 later",
                        "verdict": "unfixable",
                    },
                )
            ],
        )
        self.assertEqual(len(resume.calls), 1)
        _repo, _number, message = resume.calls[0]
        self.assertIn("missing test for the empty row", message)
        self.assertNotIn("confirm the p99 later", message)
        self.assertEqual(result.followups, ())
        self.assertEqual(events, [])

    def test_a_red_checks_record_with_unfixables_files_before_it_resumes(self):
        self.seed("verdict_ready")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, _, events = self.settle(
            "checks_red",
            record,
            history,
            filed,
            tracker,
            resume,
            launcher,
            failing_checks=("lint",),
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertEqual(
            filed.calls,
            [
                (
                    REPO,
                    NUMBER,
                    SHA_A,
                    {
                        "severity": "normal",
                        "text": "confirm the p99 later",
                        "verdict": "unfixable",
                    },
                )
            ],
        )
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual(result.followups, ())
        self.assertEqual(events, [])

    def test_a_red_checks_filing_failure_refuses_before_any_resume(self):
        self.seed("verdict_ready")
        resume, launcher = FakeResume(), FakeLaunch()
        history = {}
        filed = FakeFollowups(error=RuntimeError("boom"))
        tracker = FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, err, events = self.settle(
            "checks_red",
            record,
            history,
            filed,
            tracker,
            resume,
            launcher,
            failing_checks=("lint",),
        )
        self.assertEqual(result.outcome, "refused")
        self.assertEqual((result.stage, result.action), ("verdict_ready", "none"))
        self.assertEqual((resume.calls, launcher.calls), ([], []))
        row = self.store.pipeline_get(REPO, NUMBER)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(
            (row["stage"], row["fix_rounds"], row["updated_at"]),
            ("verdict_ready", 0, 1000.0),
        )
        self.assertEqual(tracker.calls, [])
        self.assertEqual(history, {})
        self.assertEqual(events, [])
        self.assertIn("follow-up filing failed", err)

    def test_a_wait_with_an_unfixable_record_files_nothing(self):
        self.seed("verdict_ready")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, _, events = self.settle(None, record, history, filed, tracker, resume, launcher)
        self.assertEqual(result.outcome, "noop")
        self.assertEqual(filed.calls, [])
        self.assertEqual((resume.calls, launcher.calls), ([], []))
        self.assertEqual(events, [])

    def test_a_red_checks_notice_pass_files_before_it_resumes(self):
        self.seed("verdict_ready")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        result, _, _, _ = self.settle(
            "checks_red",
            record,
            history,
            filed,
            tracker,
            resume,
            launcher,
            failing_checks=("lint",),
            local_ahead=2,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertTrue(result.notice)
        self.assertEqual(len(filed.calls), 1)
        self.assertEqual(filed.calls[0][:3], (REPO, NUMBER, SHA_A))
        self.assertEqual(result.followups, ())

    def test_a_notice_pass_defers_filing_to_the_findings_pass(self):
        self.seed("sent_back", rounds=1)
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed, tracker = {}, FakeFollowups(), FakeTracker()
        record = dict(
            mixed_record(),
            findings=list(mixed_record()["findings"]),
        )
        noticed, _, _, _ = self.settle(
            "record_block", record, history, filed, tracker, resume, launcher, local_ahead=2
        )
        self.assertEqual(noticed.outcome, "resumed")
        self.assertTrue(noticed.notice)
        self.assertEqual(filed.calls, [])
        self.assertEqual(history, {})
        result, _, _, _ = self.settle(
            "record_block",
            record,
            history,
            filed,
            tracker,
            resume,
            launcher,
            last_reason=drive.UNPUSHED_NOTICE,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertFalse(result.notice)
        self.assertEqual(len(filed.calls), 1)
        self.assertEqual(filed.calls[0][:3], (REPO, NUMBER, SHA_A))
        self.assertEqual(
            history,
            {
                (REPO, NUMBER): {
                    "previous": [{"severity": "normal", "text": "missing test for the empty row"}],
                    "earlier": [],
                }
            },
        )

    def test_a_repeated_attention_pass_reuses_the_same_filing_key(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        history, filed = {}, FakeFollowups()
        first, _, _, _ = self.settle(
            "record_block",
            unfixable_record(verdict="block"),
            history,
            filed,
            None,
            resume,
            launcher,
        )
        second, _, _, _ = self.settle(
            "record_block",
            unfixable_record(verdict="block"),
            history,
            filed,
            None,
            resume,
            launcher,
        )
        self.assertEqual((first.outcome, second.outcome), ("attention", "attention"))
        self.assertEqual(len(filed.calls), 2)
        self.assertEqual(filed.calls[0], filed.calls[1])

    def test_missing_seams_and_a_missing_row_fail_closed(self):
        self.seed("in_review")
        resume, launcher = FakeResume(), FakeLaunch()
        with self.assertRaises(TypeError):
            drive.pipeline_sendback_step(
                self.store,
                REPO,
                NUMBER,
                now=2000.0,
                event="record_block",
                record=block_record(),
                stored_head=SHA_A,
                observed_head=SHA_A,
                max_fix_rounds=MAX_FIX,
                resume_fn=resume,
                launch_fn=launcher,
                ask_history={},
                file_followup=None,
            )
        with self.assertRaises(TypeError):
            drive.pipeline_sendback_step(
                self.store,
                REPO,
                NUMBER,
                now=2000.0,
                event="record_block",
                record=block_record(),
                stored_head=SHA_A,
                observed_head=SHA_A,
                max_fix_rounds=MAX_FIX,
                resume_fn=resume,
                launch_fn=launcher,
                ask_history=None,
                file_followup=FakeFollowups(),
            )
        with self.assertRaises(ValueError):
            drive.pipeline_sendback_step(
                self.store,
                REPO,
                4242,
                now=2000.0,
                event="record_block",
                record=block_record(),
                stored_head=SHA_A,
                observed_head=SHA_A,
                max_fix_rounds=MAX_FIX,
                resume_fn=resume,
                launch_fn=launcher,
                ask_history={},
                file_followup=FakeFollowups(),
            )


if __name__ == "__main__":
    unittest.main()
