"""The reset-wait retry: fake run, fake clock, fake sleep only.

No test sleeps, calls `gh`, or touches the network: the run seam is a
script, `now` reads a counter the script and the fake sleep advance,
and every wait is recorded instead of taken.
"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import settings
from korapy.github import gh
from korapy.github import retry


class Clock:
    def __init__(self, start=1000.0):
        self.t = start
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class ScriptedRun:
    """One outcome per call, in order; advances the clock per call."""

    def __init__(self, clock, outcomes, advance=0.0):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.advance = advance
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        self.clock.t += self.advance
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def rate_limit_payload(clock, *, core_in=300.0, graphql_in=900.0):
    return json.dumps(
        {
            "resources": {
                "core": {"limit": 5000, "remaining": 0, "reset": int(clock.t + core_in)},
                "graphql": {"limit": 5000, "remaining": 0, "reset": int(clock.t + graphql_in)},
            }
        }
    )


def limited(text="gh: API rate limit exceeded (HTTP 403), retry after 62"):
    return gh.GhError("unavailable", text)


class RunWithResetWaitTest(unittest.TestCase):
    def run_retry(self, run, clock, budget=1800.0, args=("api", "repos/acme/lib/pulls/7")):
        return retry.run_with_reset_wait(
            run, list(args), budget_s=budget, now=clock.now, sleep=clock.sleep
        )

    def test_success_needs_no_rate_limit_read_and_no_sleep(self):
        clock = Clock()
        run = ScriptedRun(clock, ["ok"])
        self.assertEqual(self.run_retry(run, clock), "ok")
        self.assertEqual(run.calls, [["api", "repos/acme/lib/pulls/7"]])
        self.assertEqual(clock.sleeps, [])

    def test_reset_comes_from_rate_limit_not_the_guessed_text(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock), "ok"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_retry(run, clock), "ok")
        # The message guessed 62s; the reported core reset is 300s out.
        self.assertEqual(sum(clock.sleeps), 300.0 + retry.RESET_MARGIN_S)
        # Sliced into short naps so a stop ends the wait within one nap.
        self.assertGreater(len(clock.sleeps), 1)
        self.assertTrue(all(0.0 < nap <= gh._PACING_NAP_S for nap in clock.sleeps))
        self.assertEqual(run.calls[1], ["api", "rate_limit"])
        self.assertEqual(len(run.calls), 3)
        self.assertIn(f"waited {300.0 + retry.RESET_MARGIN_S:g}s", err.getvalue())

    def test_graphql_answer_uses_the_graphql_reset(self):
        clock = Clock()
        run = ScriptedRun(
            clock,
            [limited("GraphQL: API rate limit exceeded"), rate_limit_payload(clock), "ok"],
        )
        self.run_retry(run, clock)
        self.assertEqual(sum(clock.sleeps), 900.0 + retry.RESET_MARGIN_S)
        self.assertTrue(all(0.0 < nap <= gh._PACING_NAP_S for nap in clock.sleeps))

    def test_each_rate_limit_event_reads_rate_limit_once(self):
        clock = Clock()
        run = ScriptedRun(
            clock,
            [limited(), rate_limit_payload(clock), limited(), rate_limit_payload(clock), "ok"],
        )
        self.run_retry(run, clock)
        self.assertEqual(
            [c for c in run.calls if c == ["api", "rate_limit"]],
            [["api", "rate_limit"], ["api", "rate_limit"]],
        )
        self.assertEqual(len(run.calls), 5)

    def test_give_up_past_the_budget_names_the_reset_and_never_sleeps(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock, core_in=3600.0)])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock, budget=60.0)
        self.assertEqual(caught.exception.kind, "unavailable")
        reset_text = retry.reset_text(clock.t + 3600.0)
        self.assertIn(f"rate limited until {reset_text}", str(caught.exception))
        self.assertIn("giving up after 60s", str(caught.exception))
        # The give-up keeps the reported reset as a parseable wait, so the
        # tracker mapping reads seconds until the reset, not the default.
        self.assertIn("retry after 3605s", str(caught.exception))
        self.assertEqual(gh.retry_after_s(str(caught.exception)), 3605.0)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(len(run.calls), 2)

    def test_the_bound_is_wall_clock_around_the_calls(self):
        # Each call (a pacer nap rides inside it) burns 80s of the 100s
        # budget, so a reset 300s out is already past the bound.
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock)], advance=80.0)
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock, budget=100.0)
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertEqual(clock.sleeps, [])

    def test_a_wait_that_would_cross_the_deadline_gives_up(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock, core_in=90.0)])
        with self.assertRaises(gh.GhError):
            self.run_retry(run, clock, budget=50.0)
        self.assertEqual(clock.sleeps, [])

    def test_non_rate_limit_errors_are_not_retried(self):
        clock = Clock()
        boom = gh.GhError("other", "boom")
        run = ScriptedRun(clock, [boom])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertIs(caught.exception, boom)
        self.assertEqual(len(run.calls), 1)

    def test_a_timeout_is_not_retried_bare(self):
        # A timeout means the first call may have landed: the helper
        # retries rate-limit answers only, never a bare timeout.
        clock = Clock()
        run = ScriptedRun(clock, [gh.GhError("unavailable", "gh timed out after 30s")])
        with self.assertRaises(gh.GhError):
            self.run_retry(run, clock, args=("api", "--method", "POST", "x/comments"))
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(clock.sleeps, [])

    def test_a_rate_limited_comment_post_retries_bare(self):
        # A rate-limit answer means the POST was rejected and never
        # landed, so the same POST retries without any guard.
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock), "posted"])
        out = self.run_retry(
            run, clock, args=("api", "--method", "POST", "repos/acme/lib/issues/7/comments")
        )
        self.assertEqual(out, "posted")
        self.assertEqual(run.calls[0], run.calls[2])

    def test_an_unreadable_rate_limit_read_gives_up_without_guessing(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), "not json"])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("giving up after 1800s", str(caught.exception))
        # No reported reset survives, so the mapping keeps the default.
        self.assertEqual(gh.retry_after_s(str(caught.exception)), gh.GRAPHQL_COOLDOWN_S)
        self.assertEqual(clock.sleeps, [])

    def test_a_secondary_limit_has_no_reset_to_wait_for(self):
        clock = Clock()
        run = ScriptedRun(
            clock, [limited("You have exceeded a secondary rate limit"), rate_limit_payload(clock)]
        )
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertEqual(caught.exception.kind, "unavailable")
        # A secondary answer carries no reset, so the mapping keeps the default.
        self.assertEqual(gh.retry_after_s(str(caught.exception)), gh.GRAPHQL_COOLDOWN_S)
        self.assertEqual(clock.sleeps, [])

    def test_reset_in_the_past_retries_without_sleeping(self):
        clock = Clock()
        payload = json.dumps(
            {"resources": {"core": {"reset": int(clock.t - 5)}, "graphql": {"reset": 0}}}
        )
        run = ScriptedRun(clock, [limited(), payload, "ok"])
        self.assertEqual(self.run_retry(run, clock), "ok")
        self.assertEqual(clock.sleeps, [])

    def test_the_same_past_reset_twice_gives_up_instead_of_looping(self):
        clock = Clock()
        payload = json.dumps(
            {"resources": {"core": {"reset": int(clock.t - 5)}, "graphql": {"reset": 0}}}
        )
        run = ScriptedRun(clock, [limited(), payload, limited(), payload])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("giving up after 1800s", str(caught.exception))
        # The reset already passed, so the kept wait is zero, never a guess.
        self.assertIn("retry after 0s", str(caught.exception))
        self.assertEqual(gh.retry_after_s(str(caught.exception)), 0.0)
        self.assertEqual(len(run.calls), 4)
        self.assertEqual(clock.sleeps, [])

    def test_a_past_reset_with_a_spent_budget_gives_up_without_retrying(self):
        clock = Clock()
        payload = json.dumps(
            {"resources": {"core": {"reset": int(clock.t - 5)}, "graphql": {"reset": 0}}}
        )
        # Each call burns 80s of the 100s budget, so the reset is
        # already past and the bound already spent: no retry.
        run = ScriptedRun(clock, [limited(), payload], advance=80.0)
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock, budget=100.0)
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("giving up after 100s", str(caught.exception))
        # The reset already passed, so the kept wait is zero, never a guess.
        self.assertIn("retry after 0s", str(caught.exception))
        self.assertEqual(gh.retry_after_s(str(caught.exception)), 0.0)
        self.assertEqual(len(run.calls), 2)
        self.assertEqual(clock.sleeps, [])

    def test_an_acquire_raise_on_the_first_call_names_no_reset(self):
        # The ticket's failing shape: the first call's acquire raises
        # before any rate_limit read, so no reset exists to name. The
        # helper re-raises the pacer's own error unchanged.
        clock = Clock()
        pacing = gh.GhError(
            "unavailable", "GraphQL pacing: 1 points unavailable for 120s; retry later"
        )
        run = ScriptedRun(clock, [pacing])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertIs(caught.exception, pacing)
        self.assertNotIn("rate limited until", str(caught.exception))
        self.assertEqual(run.calls, [["api", "repos/acme/lib/pulls/7"]])
        self.assertEqual(clock.sleeps, [])

    def test_an_acquire_raise_after_a_reset_read_propagates_unchanged(self):
        # An acquire raise is not a rate-limit answer, so even when a
        # reset was already read for an earlier attempt the helper
        # re-raises the pacer's own error at once: no second reset
        # read, no sleep, no retry, and no reset named.
        clock = Clock()
        payload = json.dumps(
            {"resources": {"core": {"reset": int(clock.t - 5)}, "graphql": {"reset": 0}}}
        )
        pacing = gh.GhError(
            "unavailable", "GraphQL pacing: 1 points unavailable for 120s; retry later"
        )
        run = ScriptedRun(clock, [limited(), payload, pacing])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertIs(caught.exception, pacing)
        self.assertNotIn("rate limited until", str(caught.exception))
        self.assertEqual(len(run.calls), 3)
        self.assertEqual(clock.sleeps, [])

    def test_a_stop_request_ends_the_reset_wait_within_one_nap(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock)])
        stop_at = clock.t + 3 * gh._PACING_NAP_S
        with self.assertRaises(gh.GhError) as caught:
            retry.run_with_reset_wait(
                run,
                ["api", "repos/acme/lib/pulls/7"],
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                stop=lambda: clock.t >= stop_at,
            )
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("stop requested", str(caught.exception))
        # Three naps, not the full 305s wait; the retried call never ran.
        self.assertEqual(len(run.calls), 2)
        self.assertEqual(sum(clock.sleeps), 3 * gh._PACING_NAP_S)

    def test_a_preset_stop_request_sleeps_nothing(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock)])
        with self.assertRaises(gh.GhError) as caught:
            retry.run_with_reset_wait(
                run,
                ["api", "repos/acme/lib/pulls/7"],
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                stop=lambda: True,
            )
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(len(run.calls), 2)

    def test_reported_wait_counts_reset_sleep_only(self):
        # The bound is wall-clock around every call and sleep, so pacer
        # naps inside the retried call consume it too; the stderr total
        # still counts the reset naps only, never the inner naps.
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock), "ok"], advance=80.0)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(self.run_retry(run, clock), "ok")
        self.assertIn(f"waited {sum(clock.sleeps):g}s", err.getvalue())
        self.assertGreater(clock.t - 1000.0, sum(clock.sleeps))

    def test_a_preset_custom_stop_never_interrupts_an_inner_pacer_wait(self):
        # The documented split: a caller-supplied stop governs the
        # reset naps; naps inside the retried call consult only the
        # global seam flag, so a preset custom stop never interrupts
        # them. The inner take drains a spent bucket through fake naps.
        clock = Clock()
        with tempfile.TemporaryDirectory() as tmp:
            pacer = gh.GraphqlPacer(
                os.path.join(tmp, "pacing.json"),
                capacity=4.0,
                refill_per_min=60.0,
                max_wait_s=120.0,
                now=clock.now,
                sleep=clock.sleep,
            )
            pacer.charge(cost=4.0, resource="core")

            def attempt(args):
                pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
                return "ok"

            out = retry.run_with_reset_wait(
                attempt,
                ["api", "repos/acme/lib/pulls/7"],
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                stop=lambda: True,
            )
        self.assertEqual(out, "ok")

    def test_an_out_of_range_reset_gives_up_without_crashing(self):
        clock = Clock()
        payload = json.dumps({"resources": {"core": {"reset": 10**1000}, "graphql": {"reset": 0}}})
        run = ScriptedRun(clock, [limited(), payload])
        with self.assertRaises(gh.GhError) as caught:
            self.run_retry(run, clock)
        self.assertEqual(caught.exception.kind, "unavailable")
        self.assertIn("an unread reset", str(caught.exception))
        self.assertEqual(clock.sleeps, [])


class StubPacer:
    def __init__(self):
        self.acquired = []
        self.cooldowns = []

    def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
        self.acquired.append(cost)

    def cooldown(self, seconds):
        self.cooldowns.append(seconds)


class PacedRunIntegrationTest(unittest.TestCase):
    def test_the_paced_seam_waits_and_retries_through_one_run(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock), "ok"])
        pacer = StubPacer()
        out = gh.paced_run_with_reset_wait(
            ["api", "repos/acme/lib/pulls/7"],
            run=lambda args, **kwargs: run(args),
            pacer=pacer,
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(out, "ok")
        # Every attempt, the rate_limit read included, ran paced.
        self.assertEqual(len(pacer.acquired), 3)
        self.assertEqual(sum(clock.sleeps), 300.0 + retry.RESET_MARGIN_S)
        # The guessed 62s cooldown never lands: the reported reset is
        # the only wait a retry-managed call takes.
        self.assertEqual(pacer.cooldowns, [])

    def test_a_configured_budget_flows_through_the_paced_seam(self):
        clock = Clock()
        run = ScriptedRun(clock, [limited(), rate_limit_payload(clock, core_in=3600.0)])
        self.addCleanup(gh.reset_default_budget_s)
        gh.reset_default_budget_s()
        with mock.patch.object(retry, "retry_max_wait_s", return_value=50):
            with self.assertRaises(gh.GhError) as caught:
                gh.paced_run_with_reset_wait(
                    ["api", "repos/acme/lib/pulls/7"],
                    run=lambda args, **kwargs: run(args),
                    pacer=StubPacer(),
                    now=clock.now,
                    sleep=clock.sleep,
                )
        self.assertIn("giving up after 50s", str(caught.exception))
        self.assertEqual(clock.sleeps, [])

    def test_the_caller_tag_threads_through_to_the_paced_call(self):
        clock = Clock()
        seen = {}

        def fake_paced(args, **kwargs):
            seen.update(kwargs)
            return "ok"

        with mock.patch.object(gh, "paced_run", side_effect=fake_paced):
            out = gh.paced_run_with_reset_wait(
                ["api", "repos/acme/lib/pulls/7"],
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                caller="merge",
            )
        self.assertEqual(out, "ok")
        self.assertEqual(seen.get("caller"), "merge")

    def test_the_caller_tag_defaults_to_drive(self):
        clock = Clock()
        seen = {}

        def fake_paced(args, **kwargs):
            seen.update(kwargs)
            return "ok"

        with mock.patch.object(gh, "paced_run", side_effect=fake_paced):
            gh.paced_run_with_reset_wait(
                ["api", "repos/acme/lib/pulls/7"],
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertEqual(seen.get("caller"), "drive")


class LoopShareStopTest(unittest.TestCase):
    """A loop-class stop re-raises at once: no reset read, no reset sleep.

    The loop share fails fast at the reserve, and the message never
    names a rate limit, so the reset-wait retry does not mistake the
    stop for a provider limit: the step stops early and the reserved
    remainder stays for agent and forge-action calls.
    """

    def test_loop_class_stop_never_reads_the_reset_or_sleeps(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as tmp:
            pacer = gh.GraphqlPacer(
                os.path.join(tmp, "pacing.json"),
                capacity=40.0,
                max_wait_s=0.0,
                now=clock.now,
                sleep=clock.sleep,
            )
            pacer.acquire(cost=10.0, resource="core")
            calls = []

            def run(args, **kwargs):
                calls.append(list(args))
                return "{}"

            with self.assertRaises(gh.GhError) as caught:
                gh.paced_run_with_reset_wait(
                    ["api", "repos/acme/app"],
                    run=run,
                    pacer=pacer,
                    budget_s=1800.0,
                    now=clock.now,
                    sleep=clock.sleep,
                )
        self.assertIn("loop share exhausted", str(caught.exception))
        self.assertFalse(gh.is_rate_limited(str(caught.exception)))
        # Not even the `rate_limit` reset read ran: the failure is the
        # acquire itself, before the first attempt.
        self.assertEqual(calls, [])
        self.assertEqual(clock.sleeps, [])

    def test_loop_share_text_through_reset_wait_never_sleeps_or_retries(self):
        clock = Clock()
        message = (
            "loop share exhausted (1 points would dip into the "
            "30-point reserve kept for agent calls); retry next pass"
        )
        self.assertFalse(gh.is_rate_limited(message))
        calls = []

        def run(args):
            calls.append(list(args))
            raise gh.GhError("unavailable", message)

        with self.assertRaises(gh.GhError) as caught:
            retry.run_with_reset_wait(
                run,
                ["api", "repos/acme/app"],
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertIn("loop share exhausted", str(caught.exception))
        self.assertFalse(gh.is_rate_limited(str(caught.exception)))
        # The loop-share stop is not a rate limit, so the helper
        # re-raises at once: no `rate_limit` reset read, no reset
        # sleep, and no second attempt.
        self.assertEqual(calls, [["api", "repos/acme/app"]])
        self.assertEqual(clock.sleeps, [])


class GraphqlRun:
    """A scripted raw `gh` runner: one outcome per call, kwargs accepted."""

    def __init__(self, clock, outcomes):
        self.clock = clock
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), dict(kwargs)))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class GraphqlWithResetWaitTest(unittest.TestCase):
    QUERY = "query Threads($owner: String!) { repository { id } }"

    def test_success_costs_one_read_and_no_rate_limit_read(self):
        clock = Clock()
        run = GraphqlRun(clock, [json.dumps({"data": {"repository": {"id": "R_1"}}})])
        pacer = StubPacer()
        out = gh.graphql_with_reset_wait(
            self.QUERY,
            run=run,
            pacer=pacer,
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
            owner="example",
        )
        self.assertEqual(out, {"repository": {"id": "R_1"}})
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(run.calls[0][1], {"paced": True})
        self.assertEqual(pacer.acquired, [gh.GRAPHQL_CALL_COST])
        self.assertEqual(pacer.cooldowns, [])
        self.assertEqual(clock.sleeps, [])

    def test_rate_limit_waits_for_the_graphql_reset_not_the_guess(self):
        clock = Clock()
        run = GraphqlRun(
            clock, [limited("GraphQL: API rate limit exceeded"), rate_limit_payload(clock), None]
        )
        pacer = StubPacer()
        run.outcomes[-1] = json.dumps({"data": {"repository": {"id": "R_1"}}})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out = gh.graphql_with_reset_wait(
                self.QUERY,
                run=run,
                pacer=pacer,
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertEqual(out, {"repository": {"id": "R_1"}})
        # The message guessed nothing; the reported graphql reset is 900s out.
        self.assertEqual(sum(clock.sleeps), 900.0 + retry.RESET_MARGIN_S)
        self.assertGreater(len(clock.sleeps), 1)
        self.assertTrue(all(0.0 < nap <= gh._PACING_NAP_S for nap in clock.sleeps))
        self.assertEqual(len([c for c, _ in run.calls if c == ["api", "rate_limit"]]), 1)
        self.assertIn(f"waited {900.0 + retry.RESET_MARGIN_S:g}s", err.getvalue())
        # The guessed cooldown never lands on the shared bucket.
        self.assertEqual(pacer.cooldowns, [])
        # Every attempt, the rate_limit read included, ran paced.
        self.assertEqual(
            pacer.acquired, [gh.GRAPHQL_CALL_COST, gh.REST_READ_COST, gh.GRAPHQL_CALL_COST]
        )

    def test_rest_kind_text_uses_the_core_reset(self):
        clock = Clock()
        run = GraphqlRun(clock, [limited(), rate_limit_payload(clock), None])
        run.outcomes[-1] = json.dumps({"data": {"ok": True}})
        gh.graphql_with_reset_wait(
            self.QUERY,
            run=run,
            pacer=StubPacer(),
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(sum(clock.sleeps), 300.0 + retry.RESET_MARGIN_S)

    def test_a_rate_limited_error_body_retries(self):
        clock = Clock()
        body = json.dumps({"errors": [{"type": "RATE_LIMITED", "message": "slow down"}]})
        run = GraphqlRun(clock, [body, rate_limit_payload(clock), None])
        run.outcomes[-1] = json.dumps({"data": {"ok": True}})
        out = gh.graphql_with_reset_wait(
            self.QUERY,
            run=run,
            pacer=StubPacer(),
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(sum(clock.sleeps), 900.0 + retry.RESET_MARGIN_S)

    def test_a_mutation_paces_at_mutation_cost(self):
        clock = Clock()
        run = GraphqlRun(clock, [json.dumps({"data": {"ok": True}})])
        pacer = StubPacer()
        gh.graphql_with_reset_wait(
            "mutation Add { addProjectV2ItemById { item { id } } }",
            run=run,
            pacer=pacer,
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(pacer.acquired, [gh.GRAPHQL_MUTATION_COST])

    def test_give_up_past_the_budget_names_the_reset(self):
        clock = Clock()
        run = GraphqlRun(
            clock,
            [
                limited("GraphQL: API rate limit exceeded"),
                rate_limit_payload(clock, graphql_in=3600.0),
            ],
        )
        with self.assertRaises(gh.GhError) as caught:
            gh.graphql_with_reset_wait(
                self.QUERY,
                run=run,
                pacer=StubPacer(),
                budget_s=60.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertEqual(caught.exception.kind, "unavailable")
        reset_text = retry.reset_text(clock.t + 3600.0)
        self.assertIn(f"rate limited until {reset_text}", str(caught.exception))
        self.assertIn("giving up after 60s", str(caught.exception))
        # The give-up keeps the reported graphql reset as a parseable wait.
        self.assertIn("retry after 3605s", str(caught.exception))
        self.assertEqual(gh.retry_after_s(str(caught.exception)), 3605.0)
        self.assertEqual(clock.sleeps, [])

    def test_non_rate_limit_errors_are_not_retried(self):
        clock = Clock()
        boom = gh.GhError("other", "boom")
        run = GraphqlRun(clock, [boom])
        with self.assertRaises(gh.GhError) as caught:
            gh.graphql_with_reset_wait(
                self.QUERY,
                run=run,
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertIs(caught.exception, boom)
        self.assertEqual(len(run.calls), 1)

    def test_a_non_dict_answer_is_an_error(self):
        # `data` is present, so the GraphQL read itself succeeds: only
        # the narrowing after the retry refuses the answer.
        for data in ([1], "text", 7, None):
            with self.subTest(data=data):
                clock = Clock()
                run = GraphqlRun(clock, [json.dumps({"data": data})])
                with self.assertRaises(gh.GhError) as caught:
                    gh.graphql_with_reset_wait(
                        self.QUERY,
                        run=run,
                        pacer=StubPacer(),
                        budget_s=1800.0,
                        now=clock.now,
                        sleep=clock.sleep,
                    )
                self.assertEqual(caught.exception.kind, "other")
                self.assertIn("unusable graphql answer", str(caught.exception))
                self.assertEqual(len(run.calls), 1)
                self.assertEqual(clock.sleeps, [])

    def test_a_secondary_limit_has_no_reset_to_wait_for(self):
        clock = Clock()
        run = GraphqlRun(
            clock,
            [limited("You have exceeded a secondary rate limit"), rate_limit_payload(clock)],
        )
        with self.assertRaises(gh.GhError):
            gh.graphql_with_reset_wait(
                self.QUERY,
                run=run,
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
            )
        self.assertEqual(clock.sleeps, [])

    def test_reset_in_the_past_retries_without_sleeping(self):
        clock = Clock()
        payload = json.dumps(
            {"resources": {"core": {"reset": 0}, "graphql": {"reset": int(clock.t - 5)}}}
        )
        run = GraphqlRun(clock, [limited("GraphQL: API rate limit exceeded"), payload, None])
        run.outcomes[-1] = json.dumps({"data": {"ok": True}})
        out = gh.graphql_with_reset_wait(
            self.QUERY,
            run=run,
            pacer=StubPacer(),
            budget_s=1800.0,
            now=clock.now,
            sleep=clock.sleep,
        )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(clock.sleeps, [])

    def test_a_configured_budget_flows_through_the_graphql_seam(self):
        clock = Clock()
        run = GraphqlRun(clock, [limited(), rate_limit_payload(clock, graphql_in=3600.0)])
        self.addCleanup(gh.reset_default_budget_s)
        gh.reset_default_budget_s()
        with mock.patch.object(retry, "retry_max_wait_s", return_value=50):
            with self.assertRaises(gh.GhError) as caught:
                gh.graphql_with_reset_wait(
                    self.QUERY, run=run, pacer=StubPacer(), now=clock.now, sleep=clock.sleep
                )
        self.assertIn("giving up after 50s", str(caught.exception))
        self.assertEqual(clock.sleeps, [])

    def test_the_caller_tag_threads_through_to_the_graphql_call(self):
        clock = Clock()
        seen = {}
        forwarded = []
        real_args = gh.graphql_args

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

        def recording_args(query, variables):
            forwarded.append(dict(variables))
            return real_args(query, variables)

        with (
            mock.patch.object(gh, "graphql", side_effect=fake_graphql),
            mock.patch.object(gh, "graphql_args", side_effect=recording_args),
        ):
            out = gh.graphql_with_reset_wait(
                self.QUERY,
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                caller="merge",
                owner="example",
            )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen.get("caller"), "merge")
        # The tag is consumed by the wrapper, never sent as a variable.
        self.assertTrue(forwarded)
        self.assertTrue(all("caller" not in variables for variables in forwarded))

    def test_the_rate_limit_read_shares_the_caller_tag(self):
        clock = Clock()
        run = GraphqlRun(
            clock,
            [
                limited("GraphQL: API rate limit exceeded"),
                json.dumps({"data": {"repository": {"id": "R_1"}}}),
            ],
        )
        paced_seen = {}

        def fake_paced(args, **kwargs):
            paced_seen.update(kwargs)
            return rate_limit_payload(clock)

        with mock.patch.object(gh, "paced_run", side_effect=fake_paced):
            with contextlib.redirect_stderr(io.StringIO()):
                out = gh.graphql_with_reset_wait(
                    self.QUERY,
                    run=run,
                    pacer=StubPacer(),
                    budget_s=1800.0,
                    now=clock.now,
                    sleep=clock.sleep,
                    caller="merge",
                    owner="example",
                )
        self.assertEqual(out, {"repository": {"id": "R_1"}})
        self.assertEqual(paced_seen.get("caller"), "merge")

    def test_the_graphql_caller_tag_defaults_to_drive(self):
        clock = Clock()
        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

        with mock.patch.object(gh, "graphql", side_effect=fake_graphql):
            gh.graphql_with_reset_wait(
                self.QUERY,
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                owner="example",
            )
        self.assertEqual(seen.get("caller"), "drive")

    def test_the_graphql_priority_defaults_to_loop(self):
        clock = Clock()
        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

        with mock.patch.object(gh, "graphql", side_effect=fake_graphql):
            gh.graphql_with_reset_wait(
                self.QUERY,
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                owner="example",
            )
        self.assertEqual(seen.get("priority"), gh.LOOP_PRIORITY)

    def test_the_agent_priority_threads_through_to_the_graphql_call(self):
        clock = Clock()
        seen = {}
        forwarded = []
        real_args = gh.graphql_args

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return {"ok": True}

        def recording_args(query, variables):
            forwarded.append(dict(variables))
            return real_args(query, variables)

        with (
            mock.patch.object(gh, "graphql", side_effect=fake_graphql),
            mock.patch.object(gh, "graphql_args", side_effect=recording_args),
        ):
            out = gh.graphql_with_reset_wait(
                self.QUERY,
                run=lambda args, **kwargs: "unused",
                pacer=StubPacer(),
                budget_s=1800.0,
                now=clock.now,
                sleep=clock.sleep,
                priority=gh.AGENT_PRIORITY,
                owner="example",
            )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen.get("priority"), gh.AGENT_PRIORITY)
        # The class is consumed by the wrapper, never sent as a variable.
        self.assertTrue(forwarded)
        self.assertTrue(all("priority" not in variables for variables in forwarded))

    def test_the_rate_limit_read_shares_the_priority(self):
        clock = Clock()
        run = GraphqlRun(
            clock,
            [
                limited("GraphQL: API rate limit exceeded"),
                json.dumps({"data": {"repository": {"id": "R_1"}}}),
            ],
        )
        paced_seen = {}

        def fake_paced(args, **kwargs):
            paced_seen.update(kwargs)
            return rate_limit_payload(clock)

        with mock.patch.object(gh, "paced_run", side_effect=fake_paced):
            with contextlib.redirect_stderr(io.StringIO()):
                out = gh.graphql_with_reset_wait(
                    self.QUERY,
                    run=run,
                    pacer=StubPacer(),
                    budget_s=1800.0,
                    now=clock.now,
                    sleep=clock.sleep,
                    priority=gh.AGENT_PRIORITY,
                    owner="example",
                )
        self.assertEqual(out, {"repository": {"id": "R_1"}})
        self.assertEqual(paced_seen.get("priority"), gh.AGENT_PRIORITY)


class PureResetTest(unittest.TestCase):
    def test_reset_epoch_maps_rest_to_core_and_graphql_to_graphql(self):
        payload = {"resources": {"core": {"reset": 111}, "graphql": {"reset": 222}}}
        self.assertEqual(retry.reset_epoch(payload, "rest"), 111.0)
        self.assertEqual(retry.reset_epoch(payload, "core"), 111.0)
        self.assertEqual(retry.reset_epoch(payload, "graphql"), 222.0)
        self.assertIsNone(retry.reset_epoch(payload, "secondary"))
        self.assertIsNone(retry.reset_epoch(payload, None))
        self.assertIsNone(retry.reset_epoch({"resources": {}}, "rest"))
        self.assertIsNone(retry.reset_epoch([], "rest"))

    def test_reset_text_is_the_give_up_spelling(self):
        self.assertEqual(retry.reset_text(1767225600.0), "2026-01-01T00:00:00Z")

    def test_an_out_of_range_reset_reads_as_unusable(self):
        payload = {"resources": {"core": {"reset": 10**1000}, "graphql": {"reset": 0}}}
        self.assertIsNone(retry.reset_epoch(payload, "rest"))
        self.assertIsNone(retry.reset_epoch({"resources": {"core": {}}}, "rest"))

    def test_an_out_of_range_reset_spells_as_unread(self):
        self.assertEqual(retry.reset_text(1e30), "an unread reset")
        self.assertEqual(retry.reset_text(float("inf")), "an unread reset")


class SettingTest(unittest.TestCase):
    def test_default_and_the_one_reader(self):
        self.assertEqual(settings.REGISTRY["github.retry_max_wait_s"].default, 1800)
        empty = settings.resolve(env={})
        with mock.patch.object(settings, "load", return_value=empty):
            self.assertEqual(retry.retry_max_wait_s(), 1800)
        resolved = settings.resolve(project={"github": {"retry_max_wait_s": 123}}, env={})
        self.assertEqual(retry.retry_max_wait_s(resolved), 123)
        with mock.patch.object(settings, "load", return_value=resolved):
            self.assertEqual(retry.retry_max_wait_s(), 123)

    def test_provider_is_registered(self):
        self.assertIn("korapy.github.retry", settings.PROVIDERS)

    def test_negative_wait_is_a_settings_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(project={"github": {"retry_max_wait_s": -1}}, env={})


if __name__ == "__main__":
    unittest.main()
