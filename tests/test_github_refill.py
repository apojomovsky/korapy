"""The shared bucket's refill rate as a setting (ticket 1142).

`github.refill_per_min` (default 60) replaces the hard-coded pacer
refill: the pass's read allowance spends against this bucket rate,
and a value the account's hourly budget cannot sustain over an hour
is a configuration error. Offline: a temp state dir and a fake
clock, no network and no GitHub calls.
"""

import os
import tempfile
import unittest
from unittest import mock

from korapy import settings
from korapy.github import gh


class RefillSettingTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gh.reset_default_refill_per_min)
        gh.reset_default_refill_per_min()

    def test_default_is_unchanged(self):
        self.assertEqual(gh.DEFAULT_REFILL_PER_MIN, gh.GRAPHQL_REFILL_PER_MIN)
        self.assertEqual(settings.REGISTRY["github.refill_per_min"].default, 60)

    def test_provider_is_registered(self):
        self.assertIn("korapy.github.gh", settings.PROVIDERS)

    def test_out_of_range_values_are_settings_errors(self):
        for value in (0, -3, True, "60", 84, 1000):
            with self.subTest(value=value):
                with self.assertRaises(settings.SettingsError):
                    settings.resolve(project={"github": {"refill_per_min": value}}, env={})

    def test_usable_values_resolve(self):
        for value in (1, 60, 83):
            with self.subTest(value=value):
                resolved = settings.resolve(project={"github": {"refill_per_min": value}}, env={})
                self.assertEqual(resolved["github.refill_per_min"], value)

    def test_the_one_reader_defaults_without_settings(self):
        empty = settings.resolve(env={})
        with mock.patch.object(settings, "load", return_value=empty):
            self.assertEqual(gh.refill_per_min(), 60)

    def test_the_one_reader_prefers_the_setting(self):
        resolved = settings.resolve(project={"github": {"refill_per_min": 33}}, env={})
        self.assertEqual(gh.refill_per_min(resolved), 33)
        with mock.patch.object(settings, "load", return_value=resolved):
            self.assertEqual(gh.refill_per_min(), 33)

    def test_the_one_reader_falls_back_when_settings_break(self):
        with mock.patch.object(settings, "load", side_effect=settings.SettingsError("broken")):
            self.assertEqual(gh.refill_per_min(), 60)

    def test_the_pacer_is_built_on_the_setting(self):
        from tests.test_board_fields import _REAL_PACER_FACTORY

        resolved = settings.resolve(project={"github": {"refill_per_min": 33}}, env={})
        seen = {}

        class RecordingPacer(gh.GraphqlPacer):
            def __init__(self, path, **kwargs):
                seen["path"] = path
                seen.update(kwargs)

        # The sanctioned exemption shape: the real factory with a
        # recording class performs no I/O (path only, no state read),
        # so the default file is never touched.
        with tempfile.TemporaryDirectory(prefix="korapy-refill-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                with mock.patch.object(settings, "load", return_value=resolved):
                    with mock.patch.object(gh, "GraphqlPacer", RecordingPacer):
                        _REAL_PACER_FACTORY()
                expected = os.path.abspath(gh.pacing_path())
        self.assertEqual(seen.get("refill_per_min"), 33)
        self.assertEqual(os.path.abspath(seen["path"]), expected)

    def test_the_live_read_resolves_once_per_process(self):
        resolved = settings.resolve(project={"github": {"refill_per_min": 33}}, env={})
        with mock.patch.object(settings, "load", return_value=resolved) as loader:
            self.assertEqual(gh.refill_per_min(), 33)
            self.assertEqual(gh.refill_per_min(), 33)
            self.assertEqual(loader.call_count, 1)
        gh.reset_default_refill_per_min()
        other = settings.resolve(project={"github": {"refill_per_min": 44}}, env={})
        with mock.patch.object(settings, "load", return_value=other):
            self.assertEqual(gh.refill_per_min(), 44)

    def test_the_refill_rate_sets_the_wait(self):
        slow = gh.GraphqlPacer(os.path.join("nowhere", "pacing.json"), refill_per_min=30.0)
        fast = gh.GraphqlPacer(os.path.join("nowhere", "pacing.json"), refill_per_min=60.0)
        state = {
            "tokens": 120.0,
            "updated": 1000.0,
            "cooldown_until": 0.0,
            "backoff_s": 0.0,
            "core_tokens": 120.0,
            "graphql_tokens": 30.0,
        }
        self.assertEqual(
            slow._take(
                dict(state), 1000.0, cost=33.0, resource="graphql", priority=gh.AGENT_PRIORITY
            ),
            6.0,
        )
        self.assertEqual(
            fast._take(
                dict(state), 1000.0, cost=33.0, resource="graphql", priority=gh.AGENT_PRIORITY
            ),
            3.0,
        )


if __name__ == "__main__":
    unittest.main()
