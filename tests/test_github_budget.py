"""The GitHub request budget section (ticket 846).

Offline: the `gh` seam is never called. A canned `-i` answer (headers
plus body) goes through `gh._note_rate_limit_headers` with a fake
pacer, and the snapshot section is built from the recorded file, all
under a temp `KORAPY_STATE`.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from korapy.github import gh

T0 = 1_800_000_000.0
RESET = T0 + 3600.0

REST_REPLY = (
    "HTTP/2 200\r\n"
    "x-ratelimit-limit: 5000\r\n"
    "x-ratelimit-remaining: 4842\r\n"
    "x-ratelimit-reset: 1800003600\r\n"
    "x-ratelimit-resource: core\r\n"
    "\r\n"
    '{"resources": {}}'
)

GRAPHQL_REPLY = (
    "HTTP/2 200\r\n"
    "x-ratelimit-limit: 5000\r\n"
    "x-ratelimit-remaining: 4990\r\n"
    "x-ratelimit-reset: 1800003600\r\n"
    "x-ratelimit-resource: graphql\r\n"
    "\r\n"
    '{"data": {}}'
)


class FakePacer:
    """The pacer seam as the seam tests see it: records, never waits."""

    def __init__(self):
        self.reported = []

    def note_reported(self, resource, remaining, reset):
        self.reported.append((resource, remaining, reset))


class RecordReading(unittest.TestCase):
    def test_rest_reply_records_the_rest_bucket(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                body = gh._note_rate_limit_headers(FakePacer(), REST_REPLY, "core")
                self.assertEqual(body, '{"resources": {}}')
                recorded = budget.load()
        self.assertIsNotNone(recorded)
        self.assertEqual(
            recorded["buckets"]["rest"],
            {"remaining": 4842, "limit": 5000, "resets_at": 1800003600.0},
        )
        self.assertIsNone(recorded["buckets"]["graphql"])
        self.assertIsInstance(recorded["read_at"], float)

    def test_graphql_reply_records_the_graphql_bucket(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                gh._note_rate_limit_headers(FakePacer(), GRAPHQL_REPLY, "graphql")
                gh._note_rate_limit_headers(FakePacer(), REST_REPLY, "core")
                recorded = budget.load()
        self.assertEqual(recorded["buckets"]["graphql"]["remaining"], 4990)
        self.assertEqual(recorded["buckets"]["rest"]["remaining"], 4842)

    def test_unknown_resource_folds_into_the_default_bucket(self):
        from korapy.github import budget

        reply = REST_REPLY.replace("resource: core", "resource: search")
        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                gh._note_rate_limit_headers(FakePacer(), reply, "core")
                recorded = budget.load()
        self.assertEqual(recorded["buckets"]["rest"]["remaining"], 4842)
        self.assertIsNone(recorded["buckets"]["graphql"])

    def test_answer_without_headers_records_nothing(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                gh._note_rate_limit_headers(FakePacer(), '{"data": {}}', "core")
                self.assertIsNone(budget.load())

    def test_transport_mapping_records_the_budget(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                with mock.patch.object(gh, "_pacer", return_value=FakePacer()):
                    gh.note_transport_headers(
                        {
                            "X-RateLimit-Limit": "5000",
                            "X-RateLimit-Remaining": "4842",
                            "X-RateLimit-Reset": "1800003600",
                            "X-RateLimit-Resource": "core",
                        },
                        "core",
                    )
                    recorded = budget.load()
        self.assertIsNotNone(recorded)
        self.assertEqual(
            recorded["buckets"]["rest"],
            {"remaining": 4842, "limit": 5000, "resets_at": 1800003600.0},
        )
        self.assertIsNone(recorded["buckets"]["graphql"])

    def test_transport_mapping_with_unusable_values_records_nothing(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                with mock.patch.object(gh, "_pacer", return_value=FakePacer()):
                    gh.note_transport_headers(
                        {
                            "X-RateLimit-Limit": None,
                            "X-RateLimit-Remaining": None,
                            "X-RateLimit-Reset": None,
                        },
                        "core",
                    )
                    self.assertIsNone(budget.load())

    def test_unwritable_target_records_nothing(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            blocker = os.path.join(tmp, "blocker")
            with open(blocker, "w", encoding="utf-8") as handle:
                handle.write("not a dir")
            target = os.path.join(blocker, "budget.json")
            self.assertIsNone(budget.record("rest", 4842, 5000, RESET, now=T0, path=target))


class SnapshotSection(unittest.TestCase):
    def recorded(self):
        return {
            "read_at": T0,
            "buckets": {
                "rest": {"remaining": 1240, "limit": 5000, "resets_at": RESET},
                "graphql": {"remaining": 4990, "limit": 5000, "resets_at": RESET},
            },
        }

    def test_section_reflects_the_recorded_reading(self):
        from korapy import snapshot
        from korapy.github import budget

        doc = snapshot.build(
            now=T0,
            host="host-1",
            registry_view=[],
            quota_view={},
            settings={
                "admission.total_cap": 1,
                "admission.repo_cap": 1,
                "registry.count_toward_cap": True,
            },
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            github_view=self.recorded(),
            github_pacing=0.0,
        )
        section = doc["github"]
        self.assertEqual(
            section["buckets"]["rest"],
            {"remaining": 1240, "limit": 5000, "resets_at": RESET},
        )
        self.assertEqual(section["buckets"]["graphql"]["remaining"], 4990)
        self.assertEqual(section["read_at"], T0)
        self.assertEqual(section["pacing"], {"cooldown_remaining_s": 0.0, "limited": False})
        # The budget module shapes the same section the document carries.
        self.assertEqual(section, budget.section(self.recorded(), 0.0))

    def test_null_buckets_when_nothing_recorded(self):
        from korapy import snapshot
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                self.assertIsNone(budget.load())
        doc = snapshot.build(
            now=T0,
            host="host-1",
            registry_view=[],
            quota_view={},
            settings={
                "admission.total_cap": 1,
                "admission.repo_cap": 1,
                "registry.count_toward_cap": True,
            },
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            github_view=None,
            github_pacing=0.0,
        )
        self.assertEqual(
            doc["github"],
            {
                "buckets": {"rest": None, "graphql": None},
                "read_at": None,
                "pacing": {"cooldown_remaining_s": 0.0, "limited": False},
            },
        )

    def test_pacing_reports_a_live_cooldown(self):
        from korapy.github import budget

        section = budget.section(None, 45.5)
        self.assertEqual(section["pacing"], {"cooldown_remaining_s": 45.5, "limited": True})

    def test_human_output_renders_a_missing_limit_as_unknown(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from korapy import snapshot

        doc = {
            "github": {
                "buckets": {
                    "rest": {"remaining": 4842, "limit": None, "resets_at": RESET},
                    "graphql": None,
                },
                "read_at": T0,
                "pacing": {"cooldown_remaining_s": 0.0, "limited": False},
            }
        }
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            snapshot._show(doc)
        line = next(line for line in out.getvalue().splitlines() if "rest" in line)
        self.assertIn("rest 4842/?", line)
        self.assertNotIn("None", line)

    def test_section_never_carries_secrets(self):
        from korapy.github import budget

        token = "ghp_exampletoken1234567890"
        evil = {
            "read_at": T0,
            "buckets": {
                "rest": {
                    "remaining": 10,
                    "limit": 5000,
                    "resets_at": RESET,
                    "token": token,
                    "login": "someone",
                    "authorization": "Bearer abc",
                    "x-ratelimit-remaining": "10",
                },
                "graphql": None,
            },
        }
        section = budget.section(evil, 0.0)
        self.assertEqual(
            set(section),
            {"buckets", "read_at", "pacing"},
        )
        self.assertEqual(set(section["buckets"]["rest"]), {"remaining", "limit", "resets_at"})
        dumped = json.dumps(section)
        for secret in (token, "someone", "Bearer", "authorization", "x-ratelimit"):
            self.assertNotIn(secret, dumped)


class CooldownReading(unittest.TestCase):
    def test_cooldown_reads_a_canned_pacer_file(self):
        import json as _json

        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            target = os.path.join(tmp, "graphql-pacing.json")
            with open(target, "w", encoding="utf-8") as handle:
                _json.dump({"cooldown_until": T0 + 45.5}, handle)
            self.assertEqual(budget.cooldown_remaining(path=target, now=T0), 45.5)
            with open(target, "w", encoding="utf-8") as handle:
                _json.dump({"cooldown_until": T0 - 10.0}, handle)
            self.assertEqual(budget.cooldown_remaining(path=target, now=T0), 0.0)

    def test_missing_pacer_file_reads_as_no_cooldown(self):
        from korapy.github import budget

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            missing = os.path.join(tmp, "gone.json")
            self.assertEqual(budget.cooldown_remaining(path=missing, now=T0), 0.0)

    def test_corrupt_pacer_file_reads_as_one_backoff(self):
        from korapy.github import budget
        from korapy.github.gh import GRAPHQL_COOLDOWN_S

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            corrupt = os.path.join(tmp, "corrupt.json")
            with open(corrupt, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            self.assertEqual(
                budget.cooldown_remaining(path=corrupt, now=T0), float(GRAPHQL_COOLDOWN_S)
            )

    def test_corrupt_budget_file_reads_as_no_reading(self):
        from korapy.github import budget
        from korapy import paths

        with tempfile.TemporaryDirectory(prefix="korapy-budget-") as tmp:
            with mock.patch.dict(os.environ, {"KORAPY_STATE": tmp}):
                target = paths.github_budget_path()
                with open(target, "w", encoding="utf-8") as handle:
                    handle.write("{not json")
                self.assertIsNone(budget.load())

    def test_cooldown_remaining_docstring_scopes_the_injected_path_to_tests(self):
        from korapy.github import budget

        doc = " ".join((budget.cooldown_remaining.__doc__ or "").split())
        self.assertNotIn("no reader may reach the default pacer without an injected fake", doc)
        self.assertIn("production reads the default", doc)


class FixtureShape(unittest.TestCase):
    def test_fixture_carries_the_github_section(self):
        from pathlib import Path

        from korapy import snapshot

        root = Path(__file__).resolve().parent.parent
        with open(root / "docs" / "assets" / "dashboard-fixture.json", encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertEqual(doc["schema_version"], snapshot.SCHEMA_VERSION)
        section = doc["github"]
        for name in ("rest", "graphql"):
            bucket = section["buckets"][name]
            for key in ("remaining", "limit", "resets_at"):
                self.assertIsInstance(bucket[key], (int, float), f"{name}.{key}")
        self.assertIsInstance(section["read_at"], (int, float))
        self.assertFalse(section["pacing"]["limited"])


if __name__ == "__main__":
    unittest.main()
