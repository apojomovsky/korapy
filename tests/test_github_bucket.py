"""The shared bucket's capacity as a setting (ticket 1210).

`github.bucket_capacity` (default 330) replaces the hard-coded 120-point
bucket: one normal pass (the `drive.rest_max_calls` allowance plus the
agent reserve) fits the bucket, a smaller bucket fails the pass at the
reserve, and the refusal names its shortfall and refill wait. Offline:
a temp state dir and a fake clock, no network and no GitHub calls.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import settings
from korapy.github import budget as ghbudget
from korapy.github import gh


class BucketCapacitySettingTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gh.reset_default_bucket_capacity)
        gh.reset_default_bucket_capacity()
        self.addCleanup(gh.reset_default_refill_per_min)
        gh.reset_default_refill_per_min()

    def test_default_fits_one_pass_allowance_plus_the_reserve(self):
        from korapy import drive

        self.assertEqual(
            gh.DEFAULT_BUCKET_CAPACITY,
            drive.DEFAULT_REST_MAX_CALLS + int(gh.LOOP_RESERVE_POINTS),
        )
        self.assertEqual(gh.GRAPHQL_CAPACITY, float(gh.DEFAULT_BUCKET_CAPACITY))
        self.assertEqual(settings.REGISTRY["github.bucket_capacity"].default, 330)

    def test_provider_is_registered(self):
        self.assertIn("korapy.github.gh", settings.PROVIDERS)

    def test_at_or_below_the_reserve_is_a_settings_error(self):
        for value in (0, -3, True, "330", 30):
            with self.subTest(value=value):
                with self.assertRaises(settings.SettingsError):
                    settings.resolve(project={"github": {"bucket_capacity": value}}, env={})

    def test_usable_values_resolve(self):
        for value in (31, 330, 1000):
            with self.subTest(value=value):
                resolved = settings.resolve(project={"github": {"bucket_capacity": value}}, env={})
                self.assertEqual(resolved["github.bucket_capacity"], value)

    def test_the_one_reader_defaults_without_settings(self):
        empty = settings.resolve(env={})
        with mock.patch.object(settings, "load", return_value=empty):
            self.assertEqual(gh.bucket_capacity(), 330)

    def test_the_one_reader_prefers_the_setting(self):
        resolved = settings.resolve(project={"github": {"bucket_capacity": 400}}, env={})
        self.assertEqual(gh.bucket_capacity(resolved), 400)
        with mock.patch.object(settings, "load", return_value=resolved):
            self.assertEqual(gh.bucket_capacity(), 400)

    def test_the_one_reader_falls_back_when_settings_break(self):
        with mock.patch.object(settings, "load", side_effect=settings.SettingsError("broken")):
            self.assertEqual(gh.bucket_capacity(), 330)

    def test_the_live_read_resolves_once_per_process(self):
        resolved = settings.resolve(project={"github": {"bucket_capacity": 400}}, env={})
        with mock.patch.object(settings, "load", return_value=resolved) as loader:
            self.assertEqual(gh.bucket_capacity(), 400)
            self.assertEqual(gh.bucket_capacity(), 400)
            self.assertEqual(loader.call_count, 1)
        gh.reset_default_bucket_capacity()
        other = settings.resolve(project={"github": {"bucket_capacity": 500}}, env={})
        with mock.patch.object(settings, "load", return_value=other):
            self.assertEqual(gh.bucket_capacity(), 500)

    def test_the_pacer_is_built_on_the_setting(self):
        from tests.test_board_fields import _REAL_PACER_FACTORY

        resolved = settings.resolve(
            project={"github": {"bucket_capacity": 400, "refill_per_min": 33}}, env={}
        )
        seen = {}

        class RecordingPacer(gh.GraphqlPacer):
            def __init__(self, path, **kwargs):
                seen["path"] = path
                seen.update(kwargs)

        # The sanctioned exemption shape: the real factory with a
        # recording class performs no I/O (path only, no state read),
        # so the default file is never touched.
        with tempfile.TemporaryDirectory(prefix="korapy-bucket-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                with mock.patch.object(settings, "load", return_value=resolved):
                    with mock.patch.object(gh, "GraphqlPacer", RecordingPacer):
                        _REAL_PACER_FACTORY()
                expected = os.path.abspath(gh.pacing_path())
        self.assertEqual(seen.get("capacity"), 400)
        self.assertEqual(seen.get("refill_per_min"), 33)
        self.assertEqual(os.path.abspath(seen["path"]), expected)


class LoopShareRefusalTest(unittest.TestCase):
    def make_pacer(self, tmp, **kwargs):
        kwargs.setdefault("now", lambda: 1000.0)
        kwargs.setdefault("sleep", lambda s: None)
        return gh.GraphqlPacer(os.path.join(tmp, "pacing.json"), **kwargs)

    def test_refusal_names_the_shortfall_and_the_refill_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0)
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError) as caught:
                pacer.acquire(cost=1.0, resource="core")
            message = str(caught.exception)
            # Balance 30, reserve 30: a 1-point read is short 1 point,
            # which refills in 1s at 60 points a minute.
            self.assertIn("loop share exhausted", message)
            self.assertIn("shortfall 1 points", message)
            self.assertIn("refill needs 1s", message)

    def test_agent_class_waits_past_the_reserve_instead_of_refusing(self):
        sleeps = []
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=40.0, max_wait_s=0.0, sleep=sleeps.append)
            pacer.acquire(cost=10.0, resource="core")
            with self.assertRaises(gh.GhError):
                pacer.acquire(cost=1.0, resource="core")
            # The same point on the agent class spends the reserve.
            pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
            self.assertEqual(sleeps, [])
            with open(os.path.join(tmp, "pacing.json")) as handle:
                self.assertEqual(json.load(handle)["core_tokens"], 29.0)

    def test_agent_wait_timeout_carries_the_loop_share_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=2.0, max_wait_s=0.0)
            pacer.charge(cost=5.0, resource="core")
            with self.assertRaises(gh.GhError) as caught:
                pacer.acquire(cost=1.0, resource="core", priority=gh.AGENT_PRIORITY)
            self.assertEqual(caught.exception.kind, "unavailable")
            self.assertIn("loop share exhausted", str(caught.exception))

    def test_loop_wait_timeout_omits_the_loop_share_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            pacer = self.make_pacer(tmp, capacity=2.0, max_wait_s=0.0)
            pacer.cooldown(60.0)
            with self.assertRaises(gh.GhError) as caught:
                pacer.acquire(cost=1.0, resource="core")
            self.assertEqual(caught.exception.kind, "unavailable")
            self.assertIn("retry later", str(caught.exception))
            self.assertNotIn("loop share exhausted", str(caught.exception))


class BucketLevelsTest(unittest.TestCase):
    def write(self, tmp, raw):
        path = os.path.join(tmp, "pacing.json")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(raw)
        return path

    def test_missing_file_reads_as_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                ghbudget.bucket_levels(os.path.join(tmp, "pacing.json")),
                {"graphql": None, "core": None},
            )

    def test_balances_read_from_the_state_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(
                tmp,
                json.dumps(
                    {
                        "tokens": 300.0,
                        "updated": 1000.0,
                        "cooldown_until": 0.0,
                        "backoff_s": 0.0,
                        "core_tokens": 310.0,
                        "graphql_tokens": 299.0,
                    }
                ),
            )
            self.assertEqual(ghbudget.bucket_levels(path), {"graphql": 299.0, "core": 310.0})

    def test_corrupt_or_partial_state_reads_as_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            corrupt = self.write(tmp, "{not json")
            self.assertEqual(ghbudget.bucket_levels(corrupt), {"graphql": None, "core": None})
            partial = self.write(tmp, json.dumps({"tokens": 1.0}))
            self.assertEqual(ghbudget.bucket_levels(partial), {"graphql": None, "core": None})

    def test_bucket_levels_docstring_scopes_the_injected_path_to_tests(self):
        doc = " ".join((ghbudget.bucket_levels.__doc__ or "").split())
        self.assertNotIn("no reader reaches the default pacer without an injected path", doc)
        self.assertIn("production reads the default", doc)


if __name__ == "__main__":
    unittest.main()
