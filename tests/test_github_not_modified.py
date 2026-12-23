"""A not-modified read charges the shared bucket at its real cost (ticket 1418).

A conditional read the forge answers with 304 costs nothing on the
provider side, but the pacer used to acquire the full read cost
upfront and keep it, so the bucket sat near empty while the real
usage was a fraction of the pacer's own accounting. Now a
304-served read refunds the difference down to the configured
`github.not_modified_cost` (default 0.1), and the bucket keeps
cumulative charged totals so `korapy doctor` can print charged vs
measured calls. Offline: a temp state dir and a fake clock, no
network and no GitHub calls.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import settings
from korapy.github import budget as ghbudget
from korapy.github import gh
from korapy.github import transport


class ChargeForTest(unittest.TestCase):
    def test_a_not_modified_read_charges_the_reduced_cost(self):
        self.assertEqual(gh.charge_for("not-modified", 1.0, not_modified=0.1), 0.1)
        self.assertEqual(gh.charge_for("not-modified", 3.0, not_modified=0.1), 0.1)

    def test_a_modified_read_charges_the_full_cost(self):
        self.assertEqual(gh.charge_for("modified", 1.0, not_modified=0.1), 1.0)
        self.assertEqual(gh.charge_for("modified", 3.0, not_modified=0.1), 3.0)

    def test_an_error_keeps_the_full_charge(self):
        self.assertEqual(gh.charge_for("error", 1.0, not_modified=0.1), 1.0)
        self.assertEqual(gh.charge_for("error", 5.0, not_modified=0.1), 5.0)

    def test_an_unknown_outcome_raises(self):
        with self.assertRaises(ValueError):
            gh.charge_for("cached", 1.0, not_modified=0.1)

    def test_unusable_amounts_raise(self):
        for outcome in ("not-modified", "modified", "error"):
            with self.subTest(outcome=outcome):
                with self.assertRaises(ValueError):
                    gh.charge_for(outcome, True, not_modified=0.1)
                with self.assertRaises(ValueError):
                    gh.charge_for(outcome, 1.0, not_modified=-0.5)


class NotModifiedCostSettingTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gh.reset_default_not_modified_cost)
        gh.reset_default_not_modified_cost()

    def test_default_is_a_tenth_of_a_point(self):
        self.assertEqual(gh.NOT_MODIFIED_COST, 0.1)
        self.assertEqual(settings.REGISTRY["github.not_modified_cost"].default, 0.1)

    def test_provider_is_registered(self):
        self.assertIn("korapy.github.gh", settings.PROVIDERS)

    def test_unusable_values_are_settings_errors(self):
        for value in (0, -1, True, "0.1", 1.5, float("nan"), float("inf")):
            with self.subTest(value=value):
                with self.assertRaises(settings.SettingsError):
                    settings.resolve(project={"github": {"not_modified_cost": value}}, env={})

    def test_usable_values_resolve(self):
        for value in (0.1, 0.5, 1.0):
            with self.subTest(value=value):
                resolved = settings.resolve(
                    project={"github": {"not_modified_cost": value}}, env={}
                )
                self.assertEqual(resolved["github.not_modified_cost"], value)

    def test_the_one_reader_defaults_without_settings(self):
        empty = settings.resolve(env={})
        with mock.patch.object(settings, "load", return_value=empty):
            self.assertEqual(gh.not_modified_cost(), 0.1)

    def test_the_one_reader_prefers_the_setting(self):
        resolved = settings.resolve(project={"github": {"not_modified_cost": 0.5}}, env={})
        self.assertEqual(gh.not_modified_cost(resolved), 0.5)

    def test_the_live_read_resolves_once_per_process(self):
        resolved = settings.resolve(project={"github": {"not_modified_cost": 0.5}}, env={})
        with mock.patch.object(settings, "load", return_value=resolved) as loader:
            self.assertEqual(gh.not_modified_cost(), 0.5)
            self.assertEqual(gh.not_modified_cost(), 0.5)
            self.assertEqual(loader.call_count, 1)


class FakePacer:
    """The bucket double paced runs refund through: records balance moves."""

    def __init__(self):
        self.acquired = []
        self.refunded = []
        self.notes = []
        self.cooldowns = []

    def acquire(self, *, cost, resource="graphql", priority=None):
        self.acquired.append((cost, resource, priority))

    def charge(self, *, cost, resource="graphql"):
        self.acquired.append((cost, resource, "charge"))

    def refund(self, *, cost, resource="graphql"):
        self.refunded.append((cost, resource))

    def cooldown(self, seconds):
        self.cooldowns.append(seconds)

    def note_reported(self, resource, remaining, reset_epoch):
        self.notes.append((resource, remaining, reset_epoch))


def seed_not_modified_cost(value):
    resolved = settings.resolve(project={"github": {"not_modified_cost": value}}, env={})
    patcher = mock.patch.object(settings, "load", return_value=resolved)
    patcher.start()
    return patcher


class SignalRun:
    """A run double carrying the transport's not-modified signal."""

    def __init__(self, answer, *, last_not_modified=False, error=None):
        self.answer = answer
        self.last_not_modified = last_not_modified
        self.error = error

    def __call__(self, args, **kwargs):
        if self.error is not None:
            raise self.error
        return self.answer


class PacedRunRefundTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gh.reset_default_not_modified_cost)
        gh.reset_default_not_modified_cost()

    def test_a_not_modified_answer_refunds_the_bucket(self):
        patcher = seed_not_modified_cost(0.1)
        self.addCleanup(patcher.stop)

        run = SignalRun('{"ok": true}', last_not_modified=True)
        pacer = FakePacer()
        out = gh.paced_run(["api", "repos/acme/lib"], run=run, pacer=pacer)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(pacer.acquired, [(gh.REST_READ_COST, "core", gh.LOOP_PRIORITY)])
        self.assertEqual(pacer.refunded, [(gh.REST_READ_COST - 0.1, "core")])

    def test_a_modified_answer_keeps_the_full_charge(self):
        patcher = seed_not_modified_cost(0.1)
        self.addCleanup(patcher.stop)

        run = SignalRun('{"ok": true}', last_not_modified=False)
        pacer = FakePacer()
        gh.paced_run(["api", "repos/acme/lib"], run=run, pacer=pacer)
        self.assertEqual(pacer.acquired, [(gh.REST_READ_COST, "core", gh.LOOP_PRIORITY)])
        self.assertEqual(pacer.refunded, [])

    def test_a_run_without_the_signal_keeps_the_full_charge(self):
        patcher = seed_not_modified_cost(0.1)
        self.addCleanup(patcher.stop)
        pacer = FakePacer()
        gh.paced_run(["api", "x"], run=lambda args, **kw: "ok", pacer=pacer)
        self.assertEqual(pacer.refunded, [])

    def test_an_error_never_refunds(self):
        patcher = seed_not_modified_cost(0.1)
        self.addCleanup(patcher.stop)

        run = SignalRun("", error=gh.GhError("other", "boom"))
        run.last_not_modified = True
        pacer = FakePacer()
        with self.assertRaises(gh.GhError):
            gh.paced_run(["api", "x"], run=run, pacer=pacer)
        self.assertEqual(pacer.refunded, [])

    def test_the_refund_reads_the_public_not_modified_cost(self):
        run = SignalRun('{"ok": true}', last_not_modified=True)
        pacer = FakePacer()
        with (
            mock.patch.object(gh, "_default_not_modified_cost", return_value=0.1),
            mock.patch.object(gh, "not_modified_cost", return_value=0.5),
        ):
            gh.refund_not_modified(pacer, run, cost=gh.REST_READ_COST, resource="core")
        self.assertEqual(pacer.refunded, [(gh.REST_READ_COST - 0.5, "core")])


class GraphqlRefundTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gh.reset_default_not_modified_cost)
        gh.reset_default_not_modified_cost()

    def test_a_not_modified_graphql_read_refunds_the_bucket(self):
        patcher = seed_not_modified_cost(0.1)
        self.addCleanup(patcher.stop)

        run = SignalRun(json.dumps({"data": {"x": 1}}), last_not_modified=True)
        pacer = FakePacer()
        self.assertEqual(gh.graphql("{x}", run=run, pacer=pacer), {"x": 1})
        self.assertEqual(pacer.acquired, [(gh.GRAPHQL_CALL_COST, "graphql", gh.LOOP_PRIORITY)])
        self.assertEqual(pacer.refunded, [(gh.GRAPHQL_CALL_COST - 0.1, "graphql")])


class RefundMethodTest(unittest.TestCase):
    def make_pacer(self, tmp, **kwargs):
        kwargs.setdefault("now", lambda: 1000.0)
        kwargs.setdefault("sleep", lambda s: None)
        return gh.GraphqlPacer(os.path.join(tmp, "pacing.json"), **kwargs)

    def read_state(self, tmp):
        with open(os.path.join(tmp, "pacing.json")) as handle:
            return json.load(handle)

    def test_refund_adds_back_up_to_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=10.0)
            pacer.acquire(cost=4.0, resource="core", priority=gh.AGENT_PRIORITY)
            pacer.refund(cost=3.0, resource="core")
            state = self.read_state(tmp)
            self.assertEqual(state["core_tokens"], 9.0)
            # The shared tally follows the sub-balance back up.
            self.assertEqual(state["tokens"], 9.0)

    def test_refund_never_overfills_a_full_bucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=10.0)
            pacer.refund(cost=5.0, resource="graphql")
            state = self.read_state(tmp)
            self.assertEqual(state["graphql_tokens"], 10.0)
            self.assertEqual(state["tokens"], 10.0)

    def test_a_capped_refund_un_charges_only_what_was_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=10.0)
            pacer.acquire(cost=4.0, resource="core", priority=gh.AGENT_PRIORITY)
            pacer.refund(cost=5.0, resource="core")
            state = self.read_state(tmp)
            self.assertEqual(state["core_tokens"], 10.0)
            # Only the 4 points actually restored come back off the
            # charged total; the capped remainder never left the
            # bucket, so the total never drops below nothing-charged.
            self.assertAlmostEqual(state["charged_core"], 0.0)

    def test_refund_rejects_positional_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            with self.assertRaises(TypeError):
                pacer.refund(1.0)

    def test_reset_wait_pacer_delegates_refund(self):
        inner = FakePacer()
        wrapped = gh._ResetWaitPacer(inner)
        wrapped.refund(cost=0.9, resource="core")
        self.assertEqual(inner.refunded, [(0.9, "core")])


class ChargedTotalsTest(unittest.TestCase):
    def make_pacer(self, tmp, **kwargs):
        kwargs.setdefault("now", lambda: 1000.0)
        kwargs.setdefault("sleep", lambda s: None)
        return gh.GraphqlPacer(os.path.join(tmp, "pacing.json"), **kwargs)

    def read_state(self, tmp):
        with open(os.path.join(tmp, "pacing.json")) as handle:
            return json.load(handle)

    def test_acquires_charges_and_refunds_accumulate(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp)
            pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
            pacer.acquire(cost=3.0, resource="graphql", priority=gh.AGENT_PRIORITY)
            pacer.refund(cost=0.9, resource="core")
            state = self.read_state(tmp)
            self.assertAlmostEqual(state["charged_core"], 0.1)
            self.assertAlmostEqual(state["charged_graphql"], 3.0)

    def test_charge_accumulates_past_the_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=2.0, max_wait_s=0.0)
            pacer.charge(cost=4.0, resource="core")
            self.assertEqual(self.read_state(tmp)["charged_core"], 4.0)

    def test_an_old_state_file_without_charged_keys_reads_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pacing.json")
            with open(path, "w") as handle:
                json.dump(
                    {"tokens": 120.0, "updated": 1000.0, "cooldown_until": 0.0, "backoff_s": 0.0},
                    handle,
                )
            pacer = self.make_pacer(tmp)
            pacer.acquire(cost=1.0, resource="core")
            state = self.read_state(tmp)
            self.assertEqual(state["charged_core"], 1.0)
            self.assertEqual(state["charged_graphql"], 0.0)

    def test_a_corrupt_charged_total_resets_the_whole_bucket(self):
        # Fail closed: one corrupt total distrusts the whole file, so the
        # pacer backs off once instead of zeroing that total alone. The
        # recorder only writes numbers, so a boolean is corrupt too.
        for key in ("charged_core", "charged_graphql"):
            for bad in (True, "garbage", None, []):
                with self.subTest(key=key, bad=bad), tempfile.TemporaryDirectory() as tmp:
                    state = {
                        "tokens": 5.0,
                        "updated": 1000.0,
                        "cooldown_until": 0.0,
                        "backoff_s": 0.0,
                        "core_tokens": 5.0,
                        "graphql_tokens": 5.0,
                        "charged_core": 40.0,
                        "charged_graphql": 12.0,
                    }
                    state[key] = bad
                    with open(os.path.join(tmp, "pacing.json"), "w") as handle:
                        json.dump(state, handle)
                    pacer = self.make_pacer(tmp, capacity=100.0)
                    self.assertEqual(pacer.cooldown_remaining(), gh.GRAPHQL_COOLDOWN_S)
                    after = self.read_state(tmp)
                    for balance in ("tokens", "core_tokens", "graphql_tokens"):
                        self.assertEqual(after[balance], 100.0)
                    self.assertEqual(after["charged_core"], 0.0)
                    self.assertEqual(after["charged_graphql"], 0.0)

    def test_charged_totals_read_from_the_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pacing.json")
            pacer = self.make_pacer(tmp)
            pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
            totals = ghbudget.charged_totals(path=path)
            self.assertAlmostEqual(totals["core"], 1.0)
            self.assertAlmostEqual(totals["graphql"], 0.0)

    def test_charged_totals_read_unknown_without_a_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            totals = ghbudget.charged_totals(path=os.path.join(tmp, "missing.json"))
            self.assertEqual(totals, {"core": None, "graphql": None})

    def test_charged_totals_read_unknown_on_a_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "pacing.json")
            with open(path, "w") as handle:
                handle.write("not json")
            totals = ghbudget.charged_totals(path=path)
            self.assertEqual(totals, {"core": None, "graphql": None})

    def test_charged_totals_docstring_scopes_the_injected_path_to_tests(self):
        doc = " ".join((ghbudget.charged_totals.__doc__ or "").split())
        self.assertNotIn("no reader reaches the default pacer without an injected path", doc)
        self.assertIn("production reads the default", doc)


class TransportSignalTest(unittest.TestCase):
    def test_a_fresh_read_leaves_no_not_modified_signal(self):
        from tests.test_github_transport import FakeConnection, FakeResponse, make_transport

        conn = FakeConnection()
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"number": 7}'))
        runner = make_transport(conn)
        self.assertFalse(runner.last_not_modified)
        runner(["api", "repos/o/r/issues/7"])
        self.assertFalse(runner.last_not_modified)

    def test_a_304_answer_sets_the_not_modified_signal(self):
        from tests.test_github_transport import FakeConnection, FakeResponse, make_transport

        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues/7",
            FakeResponse(200, '{"number": 7}', headers={"etag": '"abc"'}),
        )
        runner = make_transport(conn)
        runner(["api", "repos/o/r/issues/7"])
        self.assertFalse(runner.last_not_modified)
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(304, ""))
        runner(["api", "repos/o/r/issues/7"])
        self.assertTrue(runner.last_not_modified)

    def test_a_modified_read_clears_a_stale_signal(self):
        from tests.test_github_transport import FakeConnection, FakeResponse, make_transport

        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues/7",
            FakeResponse(200, '{"number": 7}', headers={"etag": '"abc"'}),
        )
        runner = make_transport(conn)
        runner(["api", "repos/o/r/issues/7"])
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(304, ""))
        runner(["api", "repos/o/r/issues/7"])
        self.assertTrue(runner.last_not_modified)
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(200, '{"number": 8}'))
        runner(["api", "repos/o/r/issues/7"])
        self.assertFalse(runner.last_not_modified)

    def test_the_sliced_runner_forwards_the_signal(self):
        from tests.test_github_transport import FakeConnection, FakeResponse, make_transport
        from korapy import trackers

        conn = FakeConnection()
        conn.queue(
            "GET",
            "/repos/o/r/issues/7",
            FakeResponse(200, '{"number": 7}', headers={"etag": '"abc"'}),
        )
        runner = make_transport(conn)
        budget = trackers.RestBudget(10)
        sliced = budget.wrap(runner)
        self.assertFalse(sliced.last_not_modified)
        sliced(["api", "repos/o/r/issues/7"])
        self.assertFalse(sliced.last_not_modified)
        conn.queue("GET", "/repos/o/r/issues/7", FakeResponse(304, ""))
        sliced(["api", "repos/o/r/issues/7"])
        self.assertTrue(sliced.last_not_modified)


if __name__ == "__main__":
    unittest.main()
