"""The loop's needs-triage self-release: spare capacity releases triaged tickets.

The loop only starts tickets a coordinator released by hand (removing
`needs-triage`). When the coordinator is slow, the agent cap sits
mostly empty while releasable tickets wait. The opt-in triage release
lets the loop release `needs-triage` tickets itself while it has spare
capacity. Fakes only: no tracker, no store, no network.
"""

import io
import os
import tempfile
import unittest
from typing import Any
from unittest import mock

from korapy import admission, board, doctor, drive, drivestate, projects, settings, triagerelease
from korapy import tracker as iface
from tests.test_tracker import FakeTracker, reading


def ticket(number, **over):
    """One needs-triage candidate with sane defaults."""
    params: dict[str, Any] = {
        "project": "acme",
        "repo": "acme/app",
        "number": number,
        "labels": ("needs-triage", "priority:high"),
        "priority": "high",
        "has_open_blocker": False,
        "has_open_pull": False,
        "milestone": "v1",
        "created_at": float(1000 + number),
        "updated_at": float(2000 + number),
    }
    params.update(over)
    return triagerelease.TriageTicket(**params)


def config(**over):
    """One enabled triage-release config with sane defaults."""
    params: dict[str, Any] = {
        "enabled": True,
        "below": 3,
        "max_per_pass": 2,
        "max_per_day": 10,
        "milestones": (),
    }
    params.update(over)
    return triagerelease.TriageReleaseConfig(**params)


def base(**over):
    """One pick context with spare capacity and no releases today."""
    params: dict[str, Any] = {
        "live_total": 1,
        "total_cap": 4,
        "used_today": 0,
    }
    params.update(over)
    return params


class SettingsTest(unittest.TestCase):
    def test_defaults_are_off_and_bounded(self):
        self.assertIs(settings.REGISTRY["drive.triage_release.enabled"].default, False)
        self.assertEqual(settings.REGISTRY["drive.triage_release.below"].default, 3)
        self.assertEqual(settings.REGISTRY["drive.triage_release.max_per_pass"].default, 2)
        self.assertEqual(settings.REGISTRY["drive.triage_release.max_per_day"].default, 10)
        self.assertEqual(settings.REGISTRY["drive.triage_release.milestones"].default, "")

    def test_below_rejects_a_non_positive_threshold(self):
        with self.assertRaises(ValueError):
            triagerelease.parse_below(0)
        with self.assertRaises(ValueError):
            triagerelease.parse_below(-1)
        with self.assertRaises(ValueError):
            triagerelease.parse_below(True)

    def test_milestones_parse(self):
        self.assertEqual(triagerelease.parse_milestones(""), ())
        self.assertEqual(triagerelease.parse_milestones("v1, v2"), ("v1", "v2"))
        with self.assertRaises(ValueError):
            triagerelease.parse_milestones(None)


class ResolveConfigTest(unittest.TestCase):
    def resolved(self, host=None, project=None):
        """Settings built from the nested file shape, host then project."""
        return settings.resolve(host=host or {}, project=project or {}, env={})

    def table(self, **over):
        values = {
            "enabled": True,
            "below": 3,
            "max_per_pass": 2,
            "max_per_day": 10,
            "milestones": "",
        }
        values.update(over)
        return {"drive": {"triage_release": values}}

    def test_resolves_the_five_keys_from_the_host_layer(self):
        resolved = self.resolved(host=self.table())
        self.assertEqual(
            triagerelease.resolve_config(resolved),
            triagerelease.TriageReleaseConfig(
                enabled=True,
                below=3,
                max_per_pass=2,
                max_per_day=10,
                milestones=(),
            ),
        )

    def test_ops_layer_wins_over_the_host_layer(self):
        resolved = self.resolved(
            host=self.table(enabled=False, max_per_pass=2),
            project=self.table(enabled=True, max_per_pass=5),
        )
        found = triagerelease.resolve_config(resolved)
        self.assertTrue(found.enabled)
        self.assertEqual(found.max_per_pass, 5)

    def test_repo_layer_is_refused(self):
        resolved = self.resolved(host=self.table())
        values = dict(resolved.values)
        values["drive.triage_release.enabled"] = settings.Value(True, settings.REPO)
        resolved.values.update(values)
        with self.assertRaises(triagerelease.TriageReleaseError):
            triagerelease.resolve_config(resolved)


class PickTest(unittest.TestCase):
    def test_disabled_releases_nothing(self):
        found = triagerelease.pick([ticket(1)], config=config(enabled=False), **base())
        self.assertEqual(found.picked, ())
        self.assertEqual(len(found.skipped), 1)
        self.assertIn("disabled", found.skipped[0][1])

    def test_releases_highest_priority_then_oldest(self):
        rows = [
            ticket(1, priority="normal", created_at=1001.0),
            ticket(2, priority="high", created_at=1005.0),
            ticket(3, priority="high", created_at=1002.0),
        ]
        found = triagerelease.pick(rows, config=config(below=9, max_per_pass=3), **base())
        self.assertEqual([row.number for row in found.picked], [3, 2, 1])

    def test_fleet_at_threshold_releases_nothing(self):
        found = triagerelease.pick(
            [ticket(1)], config=config(), live_total=3, total_cap=4, used_today=0
        )
        self.assertEqual(found.picked, ())
        self.assertIn("below 3", found.skipped[0][1])

    def test_host_at_cap_releases_nothing(self):
        found = triagerelease.pick(
            [ticket(1)], config=config(below=9), live_total=4, total_cap=4, used_today=0
        )
        self.assertEqual(found.picked, ())
        self.assertIn("agent cap", found.skipped[0][1])

    def test_unreadable_counts_release_nothing(self):
        found = triagerelease.pick(
            [ticket(1)], config=config(), live_total=None, total_cap=4, used_today=0
        )
        self.assertEqual(found.picked, ())
        found = triagerelease.pick(
            [ticket(1)], config=config(), live_total=1, total_cap=None, used_today=0
        )
        self.assertEqual(found.picked, ())

    def test_unreadable_day_count_releases_nothing(self):
        for bad in ("x", -1, True, None, 1.5):
            with self.subTest(used_today=bad):
                found = triagerelease.pick(
                    [ticket(1), ticket(2)],
                    config=config(),
                    live_total=1,
                    total_cap=4,
                    used_today=bad,
                )
                self.assertEqual(found.picked, ())
                self.assertEqual(len(found.skipped), 2)
                for _, reason in found.skipped:
                    self.assertIn("day count unreadable", reason)
                self.assertEqual(triagerelease.skip_category(found.skipped[0][1]), "day-unknown")

    def test_unreadable_day_count_blocks_even_with_daily_cap_off(self):
        found = triagerelease.pick(
            [ticket(1)],
            config=config(max_per_day=0),
            live_total=1,
            total_cap=4,
            used_today="x",
        )
        self.assertEqual(found.picked, ())
        self.assertIn("day count unreadable", found.skipped[0][1])

    def test_day_known_helper_agrees_with_pick_and_summaries(self):
        for bad in ("x", -1, True, None, 1.5):
            with self.subTest(used_today=bad):
                self.assertFalse(triagerelease._day_known(bad))
        for good in (0, 1, 10):
            with self.subTest(used_today=good):
                self.assertTrue(triagerelease._day_known(good))

    def test_releases_stop_when_room_fills(self):
        rows = [ticket(1), ticket(2), ticket(3)]
        found = triagerelease.pick(
            rows,
            config=config(below=3, max_per_pass=5),
            live_total=1,
            total_cap=9,
            used_today=0,
        )
        self.assertEqual([row.number for row in found.picked], [1, 2])

    def test_daily_bound_exhausted_releases_nothing(self):
        found = triagerelease.pick(
            [ticket(1)],
            config=config(max_per_day=2),
            live_total=1,
            total_cap=4,
            used_today=2,
        )
        self.assertEqual(found.picked, ())
        self.assertIn("daily bound", found.skipped[0][1])

    def test_daily_bound_counts_releases(self):
        rows = [ticket(1), ticket(2), ticket(3)]
        found = triagerelease.pick(rows, config=config(max_per_pass=5, max_per_day=2), **base())
        self.assertEqual([row.number for row in found.picked], [1, 2])

    def test_no_daily_cap_releases_up_to_per_pass(self):
        rows = [ticket(1), ticket(2), ticket(3)]
        found = triagerelease.pick(
            rows, config=config(below=9, max_per_pass=3, max_per_day=0), **base()
        )
        self.assertEqual(len(found.picked), 3)

    def test_per_pass_zero_releases_nothing(self):
        found = triagerelease.pick([ticket(1)], config=config(max_per_pass=0), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("per-pass bound is zero", found.skipped[0][1])

    def test_per_pass_bound_reached(self):
        rows = [ticket(1), ticket(2), ticket(3)]
        found = triagerelease.pick(rows, config=config(max_per_pass=1), **base())
        self.assertEqual([row.number for row in found.picked], [1])
        self.assertIn("per-pass bound reached", found.skipped[1][1])

    def test_not_awaiting_triage_stays(self):
        row = ticket(1, labels=("priority:high",))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("no needs-triage label", found.skipped[0][1])

    def test_hold_label_stays(self):
        row = ticket(1, labels=("needs-triage", "priority:high", "hold"))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("hold", found.skipped[0][1])

    def test_needs_decision_stays(self):
        row = ticket(1, labels=("needs-triage", "priority:high", "needs-decision"))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("needs-decision", found.skipped[0][1])

    def test_needs_hardware_stays(self):
        row = ticket(1, labels=("needs-triage", "priority:high", "needs-hardware"))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("needs-hardware", found.skipped[0][1])

    def test_open_blocker_stays(self):
        row = ticket(1, has_open_blocker=True)
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("blocked", found.skipped[0][1])

    def test_unreadable_blocker_stays(self):
        row = ticket(1, has_open_blocker=None)
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("blocker", found.skipped[0][1])

    def test_open_pull_stays(self):
        row = ticket(1, has_open_pull=True)
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("open pull request", found.skipped[0][1])

    def test_unreadable_pulls_stays(self):
        row = ticket(1, has_open_pull=None)
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("pulls unreadable", found.skipped[0][1])

    def test_design_label_stays(self):
        row = ticket(1, labels=("needs-triage", "priority:high", "design"))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("design-question", found.skipped[0][1])

    def test_question_label_stays(self):
        row = ticket(1, labels=("needs-triage", "priority:high", "question"))
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("design-question", found.skipped[0][1])

    def test_missing_priority_stays(self):
        row = ticket(1, labels=("needs-triage",), priority="")
        found = triagerelease.pick([row], config=config(), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("priority", found.skipped[0][1])

    def test_milestone_filter_restricts_the_pool(self):
        rows = [ticket(1, milestone="v1"), ticket(2, milestone="v2")]
        found = triagerelease.pick(rows, config=config(milestones=("v2",)), **base())
        self.assertEqual([row.number for row in found.picked], [2])
        self.assertIn("milestone", found.skipped[0][1])

    def test_milestone_filter_refuses_unmilestoned(self):
        row = ticket(1, milestone=None)
        found = triagerelease.pick([row], config=config(milestones=("v2",)), **base())
        self.assertEqual(found.picked, ())
        self.assertIn("milestone", found.skipped[0][1])

    def test_no_filter_releases_any_milestone(self):
        rows = [ticket(1, milestone=None), ticket(2, milestone="v9")]
        found = triagerelease.pick(rows, config=config(max_per_pass=2), **base())
        self.assertEqual(len(found.picked), 2)


class CategoryTest(unittest.TestCase):
    def test_every_reason_has_a_bucket(self):
        reasons = [
            "triage-release disabled, waiting for the maintainer",
            "agent count unreadable, triage-release waits",
            "host agent cap unreadable, triage-release waits",
            "fleet at 3 live agents, triage-release acts below 3",
            "host at its agent cap (4 of 4), triage-release waits for room",
            "daily bound exhausted (used 2 of 2)",
            "day count unreadable, triage-release waits",
            "per-pass bound is zero, triage-release releases nothing",
            "per-pass bound reached (2)",
            "not awaiting triage (no needs-triage label)",
            "carries hold label 'hold', triage-release never releases it",
            "carries needs-decision, triage-release never releases it",
            "carries needs-hardware, triage-release never releases it",
            "blocked by an open ticket, triage-release waits",
            "blocker state unreadable, triage-release waits",
            "has an open pull request, triage-release waits",
            "linked pulls unreadable, triage-release waits",
            "carries design-question label 'design', triage-release never releases it",
            "missing priority label, triage-release waits",
            "milestone 'v1' not in triage-release milestones (v2)",
        ]
        buckets = {triagerelease.skip_category(reason) for reason in reasons}
        self.assertNotIn("other", buckets)
        # The two per-pass reasons share one bucket; everything else maps alone.
        self.assertEqual(len(buckets), len(reasons) - 1)
        self.assertEqual(
            triagerelease.skip_category("per-pass bound is zero, triage-release releases nothing"),
            triagerelease.skip_category("per-pass bound reached (2)"),
        )


class SummaryTest(unittest.TestCase):
    def test_unreadable_day_count_summary_names_unknown_daily(self):
        found = triagerelease.pick(
            [ticket(1)], config=config(), live_total=1, total_cap=4, used_today="x"
        )
        line = triagerelease.summary_line(
            found, live_total=1, total_cap=4, config=config(), used_today="x"
        )
        self.assertIn("day-unknown", line)
        self.assertIn("daily=-/10", line)
        event = triagerelease.summary_event(
            found,
            live_total=1,
            total_cap=4,
            config=config(),
            used_today="x",
            released=0,
            at=1700000000.0,
        )
        self.assertEqual(event["used"], -1)

    def test_summary_line_names_live_below_and_daily(self):
        found = triagerelease.pick([ticket(1)], config=config(), **base())
        line = triagerelease.summary_line(
            found, live_total=1, total_cap=4, config=config(), used_today=0
        )
        self.assertIn("triage-release: summary:", line)
        self.assertIn("released=1", line)
        self.assertIn("daily=0/10", line)

    def test_summary_event_is_json_safe(self):
        import json

        found = triagerelease.pick([ticket(1)], config=config(), **base())
        event = triagerelease.summary_event(
            found,
            live_total=1,
            total_cap=4,
            config=config(),
            used_today=0,
            released=1,
            at=1700000000.0,
        )
        self.assertEqual(event["event"], triagerelease.SUMMARY_EVENT)
        json.dumps(event)


class ReleaseTest(unittest.TestCase):
    def test_release_comments_once_then_removes_the_label(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["needs-triage", "priority:high"])])
        outcome = triagerelease.release(tracker, "acme/app", 7, live_total=1, below=3)
        self.assertEqual(outcome, "released")
        self.assertEqual(
            tracker.posted_comments[("acme/app", 7)],
            ["released by triage-release with 1 live agents (acts below 3)"],
        )
        self.assertIn(("remove_label", "acme/app", 7, "needs-triage"), tracker.calls)
        self.assertNotIn("needs-triage", tracker.item("acme/app", 7).labels)
        self.assertEqual(
            triagerelease.release(tracker, "acme/app", 7, live_total=1, below=3),
            "already-released",
        )

    def test_rerun_with_the_comment_posted_skips_the_comment(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["needs-triage", "priority:high"])])
        tracker.comment_bodies[("acme/app", 7)] = [
            "released by triage-release with 1 live agents (acts below 3)"
        ]
        outcome = triagerelease.release(tracker, "acme/app", 7, live_total=1, below=3)
        self.assertEqual(outcome, "released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertIn(("remove_label", "acme/app", 7, "needs-triage"), tracker.calls)

    def test_rerun_without_the_label_is_a_noop(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["priority:high"])])
        outcome = triagerelease.release(tracker, "acme/app", 7, live_total=1, below=3)
        self.assertEqual(outcome, "already-released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertNotIn(("remove_label", "acme/app", 7, "needs-triage"), tracker.calls)

    def test_tracker_errors_propagate(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["needs-triage", "priority:high"])])
        tracker.comment_errors[("acme/app", 7)] = iface.TrackerError("boom")
        with self.assertRaises(iface.TrackerError):
            triagerelease.release(tracker, "acme/app", 7, live_total=1, below=3)


class DayCountTest(unittest.TestCase):
    def test_round_trip_and_day_rollover(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-release-") as tmp:
            path = os.path.join(tmp, "triage-release-day.json")
            self.assertEqual(triagerelease.read_used(path, "2026-12-22"), 0)
            triagerelease.record_release(path, "2026-12-22")
            triagerelease.record_release(path, "2026-12-22")
            self.assertEqual(triagerelease.read_used(path, "2026-12-22"), 2)
            self.assertEqual(triagerelease.read_used(path, "2026-12-23"), 0)

    def test_corrupt_count_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-release-") as tmp:
            path = os.path.join(tmp, "triage-release-day.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{not json")
            with self.assertRaises(triagerelease.TriageReleaseError):
                triagerelease.read_used(path, "2026-12-22")

    def test_day_path_resolves_through_drivestate(self):
        self.assertTrue(drivestate.triage_release_day_path().endswith("triage-release-day.json"))


def titem(number, **over):
    """One open board item waiting for triage."""
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "kind": "issue",
        "title": f"Triage {number}",
        "body": f"body {number}",
        "state": "open",
        "author": "operator",
        "labels": ["needs-triage", "priority:high"],
        "priority": "high",
        "assignees": [],
        "url": f"https://example.com/acme/app/{number}",
        "tracker_updated_at": float(1000 + number),
        "fetched_at": float(1000 + number),
        "extra": {},
    }
    params.update(over)
    return board.Item(**params)


def ttracker(number, **over):
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "labels": ["needs-triage", "priority:high"],
        "priority": "high",
        "title": f"Triage {number}",
        "body": f"body {number}",
    }
    params.update(over)
    return reading(**params)


def tlimits(total=4):
    return admission.Limits(total=total, projects={})


class ConfigForPassTest(unittest.TestCase):
    """The pass assembly resolves per driven project, then agrees or refuses."""

    def project(self, name, root):
        return projects.Project(name=name, unit_prefix=f"{name}-agent-", root=root)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def isolated(self, config_dir):
        """Settings env reading only the temp host config, never outside."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env["KORAPY_CONFIG"] = config_dir
        return mock.patch.dict(os.environ, env, clear=True)

    def test_ops_only_setting_enables_the_pass_config(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-pass-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(
                os.path.join(ops, "korapy.toml"),
                "[drive.triage_release]\nenabled = true\n",
            )
            with self.isolated(config_dir):
                config, problem = drive.triage_release_config_for_pass(
                    [self.project("p", ops)], {"p": ["owner/app"]}
                )
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)

    def test_disagreeing_projects_are_a_problem_naming_them(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-split-") as tmp:
            roots = []
            for name, enabled in (("a", "true"), ("b", "false")):
                ops = os.path.join(tmp, name)
                os.makedirs(ops)
                self.write(
                    os.path.join(ops, "korapy.toml"),
                    f"[drive.triage_release]\nenabled = {enabled}\n",
                )
                roots.append(self.project(name, ops))
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            with self.isolated(config_dir):
                config, problem = drive.triage_release_config_for_pass(
                    roots, {"a": ["owner/a"], "b": ["owner/b"]}
                )
        self.assertIsNone(config)
        self.assertIn("a", problem)
        self.assertIn("b", problem)

    def test_mislayered_repo_key_is_a_problem_naming_the_project(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-mis-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(
                os.path.join(ops, "korapy.toml"),
                '[[repo]]\nname = "app"\n\n[repo.drive.triage_release]\nenabled = true\n',
            )
            with self.isolated(config_dir):
                config, problem = drive.triage_release_config_for_pass(
                    [self.project("p", ops)], {"p": ["owner/app"]}
                )
        self.assertIsNone(config)
        self.assertIn("p", problem)
        self.assertIn("drive.triage_release.enabled", problem)

    def test_undriven_projects_resolve_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-idle-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(
                os.path.join(ops, "korapy.toml"),
                "[drive.triage_release]\nenabled = true\n",
            )
            with self.isolated(config_dir):
                config, problem = drive.triage_release_config_for_pass(
                    [self.project("p", ops), self.project("idle", "/nonexistent")],
                    {"p": ["owner/app"]},
                )
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)

    def test_no_driven_project_reads_the_host_layer(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-host-") as tmp:
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            self.write(
                os.path.join(config_dir, "config.toml"),
                "[drive.triage_release]\nenabled = true\n",
            )
            with self.isolated(config_dir):
                config, problem = drive.triage_release_config_for_pass([], {})
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)


class RunStepTest(unittest.TestCase):
    """The claiming-pass step releases waiting tickets, then journals the decision."""

    def run_step(self, tmp, **over):
        out, err, events = io.StringIO(), io.StringIO(), []
        params: dict[str, Any] = {
            "config": config(),
            "items": [titem(7)],
            "live_set": set(),
            "limits": tlimits(),
            "driven": {"acme": ["acme/app"]},
            "hold_label": "hold",
            "hold_labels": {},
            "pulls_by_key": {("acme/app", 7): ()},
            "index_for": None,
            "pulls_max_calls": None,
            "pulls_calls": 0,
            "claims_by_key": None,
            "tracker_factory": lambda repo: FakeTracker(items=[ttracker(7)]),
            "triage_path": os.path.join(tmp, "triage-release-day.json"),
            "today": "2026-12-22",
            "now": 1796236800.0,
            "out": out,
            "err": err,
            "note": events.append,
        }
        params.update(over)
        released = drive.run_triage_release(**params)
        return released, out.getvalue(), err.getvalue(), events

    def test_idle_pass_releases_the_waiting_ticket(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            released, out, err, events = self.run_step(tmp)
        self.assertEqual(released, 1)
        self.assertIn("triage-release: released acme/app#7 priority high", out)
        self.assertIn("triage-release: summary:", out)
        self.assertEqual(err, "")
        kinds = [entry["event"] for entry in events]
        self.assertIn("triage-release", kinds)
        self.assertIn("triage-release-summary", kinds)

    def test_release_writes_comment_and_count(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            tracker = FakeTracker(items=[ttracker(7)])
            released, _, _, _ = self.run_step(tmp, tracker_factory=lambda repo: tracker)
            self.assertEqual(released, 1)
            self.assertEqual(
                tracker.posted_comments[("acme/app", 7)],
                ["released by triage-release with 0 live agents (acts below 3)"],
            )
            self.assertEqual(
                triagerelease.read_used(os.path.join(tmp, "triage-release-day.json"), "2026-12-22"),
                1,
            )

    def test_disabled_pass_releases_nothing_but_still_summarizes(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            released, out, _, events = self.run_step(tmp, config=config(enabled=False))
        self.assertEqual(released, 0)
        self.assertIn("triage-release: summary:", out)
        self.assertIn("disabled", out)
        kinds = [entry["event"] for entry in events]
        self.assertIn("triage-release-summary", kinds)

    def test_busy_fleet_releases_nothing(self):
        live = {("acme", "acme/app", n) for n in (1, 2, 3)}
        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            released, out, _, _ = self.run_step(tmp, live_set=live)
        self.assertEqual(released, 0)
        self.assertIn("at-capacity", out)

    def test_day_count_write_failure_stops_the_releases(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            tracker = FakeTracker(items=[ttracker(7), ttracker(8)])
            items = [titem(7), titem(8)]
            with mock.patch.object(
                triagerelease,
                "record_release",
                side_effect=triagerelease.TriageReleaseError("disk gone"),
            ):
                released, out, err, events = self.run_step(
                    tmp,
                    items=items,
                    config=config(below=9, max_per_pass=5),
                    tracker_factory=lambda repo: tracker,
                )
        self.assertEqual(released, 1)
        self.assertIn("cannot record the release", err)
        removals = [call for call in tracker.calls if call[0] == "remove_label"]
        self.assertEqual(len(removals), 1)
        kinds = [entry["event"] for entry in events]
        self.assertIn("triage-release-summary", kinds)

    def test_waiting_pulls_list_read_only_for_unlisted_repos(self):
        missing = FakeTracker(items=[ttracker(7)])
        missing.index = {"acme/app": {}}
        seen = []

        def index_for(repo, budget, *, merged_since=None):
            seen.append(repo)
            found = missing.pulls_index(repo, budget, merged_since=merged_since)
            return (
                {number: tuple(pulls) for number, pulls in found.by_issue.items()},
                found.calls,
                found.complete,
            )

        with tempfile.TemporaryDirectory(prefix="korapy-triage-step-") as tmp:
            released, _, _, _ = self.run_step(
                tmp,
                pulls_by_key={},
                index_for=index_for,
                pulls_max_calls=5,
                pulls_calls=0,
                tracker_factory=lambda repo: missing,
            )
        self.assertEqual(released, 1)
        self.assertEqual(seen, ["acme/app"])


class LiveOccupantsTest(unittest.TestCase):
    def test_counts_each_live_triple_once(self):
        live = {("acme", "acme/app", 7), ("acme", "acme/app", 8)}
        self.assertEqual(drive.live_occupants(live), set(live))
        self.assertEqual(drive.live_occupants(None), set())
        self.assertEqual(len(drive.live_occupants([("a", "r", 1), ("a", "r", 1)])), 1)

    def test_backfill_room_counts_the_same_occupants(self):
        live = {("acme", "acme/app", 7)}
        free = drive.backfill_free_slots(live, tlimits(total=4), {"acme": ["acme/app"]})
        decided, live_total, _ = drive.decide_triage_release(
            [],
            live_set=live,
            limits=tlimits(total=4),
            driven={"acme": ["acme/app"]},
            hold_label="hold",
            hold_labels={},
            pulls_by_key={},
            config=config(),
            used_today=0,
        )
        self.assertEqual(free, {"acme": 3})
        self.assertEqual(live_total, 1)
        self.assertEqual(decided.picked, ())


def stored_triage(path, items):
    """A board store file holding the given open items."""
    store = board.open_store(os.path.join(path, "board.sqlite"))
    for item in items:
        store.upsert_item(item, operators=["operator"], now=item.tracker_updated_at)
    return store


class PlanPreviewTest(unittest.TestCase):
    """The `--plan` preview names the release without releasing it."""

    def preview(self, tmp, **over):
        store = stored_triage(tmp, [titem(7)])
        tracker = FakeTracker(items=[ttracker(7)])
        out, err = io.StringIO(), io.StringIO()
        params: dict[str, Any] = {
            "store": store,
            "out": out,
            "err": err,
            "now": 1796236800.0,
            "projects_fn": lambda: [
                projects.Project(
                    name="acme",
                    unit_prefix="acme-agent-",
                    root=os.path.join(tmp, "ops"),
                )
            ],
            "live": frozenset(),
            "limits": tlimits(),
            "quotas": {},
            "ledger": {},
            "read_labels": lambda kind, repo, number: [],
            "hold_label": "hold",
            "pool": {},
            "repo_map": None,
            "driven": {"acme": ["acme/app"]},
            "index_for": drive.pulls_index_for(lambda repo: tracker),
            "pulls_max_calls": 20,
            "pulls_calls": 0,
            "claims_by_key": None,
            "config": config(),
            "day_path": os.path.join(tmp, "triage-release-day.json"),
            "today": "2026-12-22",
        }
        params.update(over)
        try:
            return drive.plan_triage_release_preview(**params), out.getvalue(), err.getvalue()
        finally:
            store.close()

    def test_preview_names_the_release_and_the_summary(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-plan-") as tmp:
            result, out, err = self.preview(tmp)
        self.assertIsNotNone(result)
        lines, doc = result
        text = "\n".join(lines)
        self.assertIn("triage-release: preview: would release acme/app#7 priority high", text)
        self.assertIn("triage-release: preview: waiting=1 would-release=1", text)
        self.assertIn("live=0 below=3 cap=4", text)
        self.assertIn("daily=0/10", text)
        self.assertEqual(
            [row["number"] for row in doc["would_release"]],
            [7],
        )
        self.assertFalse(os.path.exists(os.path.join(tmp, "triage-release-day.json")))

    def test_preview_marks_unlisted_pulls_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-plan-") as tmp:
            result, _, _ = self.preview(tmp, index_for=None)
        self.assertIsNotNone(result)
        lines, _ = result
        text = "\n".join(lines)
        self.assertIn("would-release=0", text)
        self.assertIn("pulls-unknown:1", text)

    def test_plan_pass_prints_preview_without_releasing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-triage-plan-") as tmp:
            store = stored_triage(tmp, [titem(7)])
            tracker = FakeTracker(items=[ttracker(7)])
            out, err = io.StringIO(), io.StringIO()
            code = drive.run_pass(
                plan=True,
                store=store,
                lock_path=os.path.join(tmp, "drive.lock"),
                out=out,
                err=err,
                now=1796236800.0,
                projects_fn=lambda: [
                    projects.Project(
                        name="acme",
                        unit_prefix="acme-agent-",
                        root=os.path.join(tmp, "ops"),
                    )
                ],
                live=frozenset(),
                limits=tlimits(),
                quotas={},
                ledger={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                pool={},
                driven={"acme": ["acme/app"]},
                index_for=drive.pulls_index_for(lambda repo: tracker),
                triage_release_config=config(),
                triage_release_day_path=os.path.join(tmp, "triage-release-day.json"),
                triage_release_today="2026-12-22",
            )
            rows = list(store.items(state="open"))
            store.close()
        self.assertEqual(code, 0)
        self.assertIn(
            "triage-release: preview: would release acme/app#7 priority high",
            out.getvalue(),
        )
        self.assertEqual(
            [sorted(item.labels) for item in rows],
            [["needs-triage", "priority:high"]],
        )
        self.assertFalse(os.path.exists(os.path.join(tmp, "triage-release-day.json")))


class DoctorRowTest(unittest.TestCase):
    def summary(self, **over):
        entry: dict[str, Any] = {
            "event": triagerelease.SUMMARY_EVENT,
            "at": 1796236800.0,
            "released": 0,
            "waiting": 0,
            "skipped": {},
            "live": 0,
            "below": 3,
            "host_cap": 4,
            "used": 0,
            "daily_cap": 10,
            "top": None,
        }
        entry.update(over)
        return entry

    def view(self, **over):
        params: dict[str, Any] = {
            "enabled": True,
            "below": 3,
            "max_per_pass": 2,
            "max_per_day": 10,
            "milestones": [],
            "used": 0,
            "cap": 10,
            "day": "2026-12-22",
        }
        params.update(over)
        return params

    def test_no_view_means_no_row(self):
        self.assertEqual(doctor.check_triage_release(None, []), [])

    def test_disabled_reads_ok(self):
        (row,) = doctor.check_triage_release(self.view(enabled=False), [])
        self.assertEqual(row.status, "ok")
        self.assertIn("disabled", row.detail)

    def test_error_view_fails(self):
        (row,) = doctor.check_triage_release({"error": "boom"}, [])
        self.assertEqual(row.status, "fail")

    def test_no_summaries_reads_ok(self):
        (row,) = doctor.check_triage_release(self.view(), [])
        self.assertEqual(row.status, "ok")
        self.assertIn("no pass has reported", row.detail)

    def test_released_pass_reads_ok(self):
        (row,) = doctor.check_triage_release(self.view(), [self.summary(released=2, used=2)])
        self.assertEqual(row.status, "ok")
        self.assertIn("released 2", row.detail)

    def test_quiet_streak_with_room_warns(self):
        tail = [self.summary(waiting=2, skipped={"held": 2}, top="held") for _ in range(3)]
        (row,) = doctor.check_triage_release(self.view(), tail)
        self.assertEqual(row.status, "warn")
        self.assertIn("released nothing", row.detail)
        self.assertIn("held", row.detail)

    def test_host_full_streak_does_not_warn(self):
        tail = [
            self.summary(
                waiting=2,
                live=4,
                below=9,
                host_cap=4,
                skipped={"host-full": 2},
                top="host-full",
            )
            for _ in range(3)
        ]
        (row,) = doctor.check_triage_release(self.view(), tail)
        self.assertEqual(row.status, "ok")
        self.assertIn("host-full", row.detail)


if __name__ == "__main__":
    unittest.main()
