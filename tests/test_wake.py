"""The wake: the pure decide and the `--check` reader (docs/29, T1).

Offline: decide runs over canned snapshots (plain data, no readers);
the check tests use a scratch state dir, injected readers and refusing
fakes for the network and launch seams the later tickets wire. No
GitHub, no agent launch, no model, no real state dir.
"""

import datetime
import io
import json
import os
import resource
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import cli, settings

T0 = datetime.datetime(2026, 10, 14, tzinfo=datetime.timezone.utc)


def event(kind="coordinator-review", ref="app#7", evidence="a question waits"):
    """One unresolved event row, as the queue reader returns it."""
    return {"kind": kind, "ref": ref, "evidence": evidence}


def quiet_snapshot(**over):
    """A snapshot with nothing to judge: no triggers, no work, no blocks."""
    snap = {
        "events": [],
        "waiting": [],
        "stuck": [],
        "block": None,
        "upgrade": None,
        "designs": [],
        "digest_due": False,
        "live_agents": 0,
        "startable": 0,
        "blocked": [],
    }
    snap.update(over)
    return snap


def refuse(*args, **kwargs):
    """A refusing seam: any call through it fails the test."""
    raise AssertionError(f"must not be called in the quiet path: {args!r} {kwargs!r}")


class DecideTest(unittest.TestCase):
    def setUp(self):
        from korapy import wake

        self.wake = wake

    def test_unresolved_events_wake_with_their_evidence(self):
        verdict = self.wake.decide(quiet_snapshot(events=[event()]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(len(verdict["triggers"]), 1)
        trigger = verdict["triggers"][0]
        self.assertEqual(trigger["kind"], "unresolved-events")
        self.assertIn("app#7", trigger["refs"])

    def test_a_waiting_stage_past_its_age_wakes(self):
        snap = quiet_snapshot(waiting=[{"ref": "app#8", "stage": "in_review", "age_s": 90000}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "stale-stage")
        self.assertIn("app#8", verdict["triggers"][0]["refs"])

    def test_a_waiting_stage_inside_its_age_stays_quiet(self):
        snap = quiet_snapshot(waiting=[{"ref": "app#8", "stage": "merging", "age_s": 60}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_stuck_ticket_wakes(self):
        snap = quiet_snapshot(stuck=[{"ref": "app#9", "detail": "fix rounds spent"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "stuck")

    def test_an_aged_quota_block_wakes(self):
        snap = quiet_snapshot(block={"blocked": True, "age_s": 7200, "detail": "refusals"})
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "block-aged")

    def test_a_young_block_stays_quiet(self):
        snap = quiet_snapshot(block={"blocked": True, "age_s": 60, "detail": "refusals"})
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unreadable_block_reads_as_no_block(self):
        verdict = self.wake.decide(quiet_snapshot(block={"blocked": False, "age_s": 0}))
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_older_tool_revision_wakes_the_upgrade(self):
        snap = quiet_snapshot(upgrade={"current": "1.2.0", "merged": "1.3.0"})
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "upgrade-due")

    def test_matching_tool_revisions_stay_quiet(self):
        snap = quiet_snapshot(upgrade={"current": "1.3.0", "merged": "1.3.0"})
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_design_waiting_on_approval_wakes(self):
        snap = quiet_snapshot(designs=[{"ref": "app#10", "detail": "needs-decision open"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "design-waiting")

    def test_a_due_digest_wakes_even_when_quiet(self):
        verdict = self.wake.decide(quiet_snapshot(digest_due=True))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "digest-due")

    def test_every_kind_fires_once_with_its_own_evidence(self):
        snap = quiet_snapshot(
            events=[event(ref="app#1")],
            waiting=[{"ref": "app#2", "stage": "sent_back", "age_s": 90000}],
            stuck=[{"ref": "app#3"}],
            block={"blocked": True, "age_s": 7200},
            upgrade={"current": "1.0", "merged": "2.0"},
            designs=[{"ref": "app#6"}],
            digest_due=True,
        )
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        kinds = [trigger["kind"] for trigger in verdict["triggers"]]
        self.assertEqual(
            kinds,
            [
                "unresolved-events",
                "stale-stage",
                "stuck",
                "block-aged",
                "upgrade-due",
                "design-waiting",
                "digest-due",
            ],
        )

    def test_live_agents_sleep_without_triggers(self):
        verdict = self.wake.decide(quiet_snapshot(live_agents=2))
        self.assertEqual(verdict["state"], "asleep")

    def test_moving_tickets_sleep_without_triggers(self):
        verdict = self.wake.decide(quiet_snapshot(startable=3))
        self.assertEqual(verdict["state"], "asleep")

    def test_triggers_beat_live_agents(self):
        verdict = self.wake.decide(quiet_snapshot(events=[event()], live_agents=2))
        self.assertEqual(verdict["state"], "awake")

    def test_a_maintainer_blocked_fleet_parks_human(self):
        snap = quiet_snapshot(blocked=[{"ref": "app#11", "reason": "needs-decision open"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-human")
        self.assertIn("app#11", verdict["reason"])

    def test_nothing_anywhere_parks_empty(self):
        verdict = self.wake.decide(quiet_snapshot())
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_missing_key_reads_as_no_trigger(self):
        verdict = self.wake.decide({})
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unparsable_age_never_wakes(self):
        snap = quiet_snapshot(waiting=[{"ref": "app#8", "stage": "in_review", "age_s": "soon"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_truthy_non_dict_block_reads_as_no_block(self):
        verdict = self.wake.decide(quiet_snapshot(block="yes"))
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unknown_stage_never_wakes(self):
        snap = quiet_snapshot(waiting=[{"ref": "app#8", "stage": "bogus", "age_s": 90000}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_stale_row_without_a_ref_stays_quiet(self):
        snap = quiet_snapshot(waiting=[{"stage": "in_review", "age_s": 90000}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_event_row_without_a_ref_stays_quiet(self):
        snap = quiet_snapshot(events=[{"kind": "coordinator-review", "evidence": "waiting"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")
        snap = quiet_snapshot(events=[{"kind": "coordinator-review", "ref": "", "evidence": "w"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_stuck_row_without_a_ref_stays_quiet(self):
        snap = quiet_snapshot(stuck=[{"detail": "fix rounds spent"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_design_row_without_a_ref_stays_quiet(self):
        snap = quiet_snapshot(designs=[{"detail": "needs-decision open"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_blocked_row_without_a_ref_parks_empty(self):
        snap = quiet_snapshot(blocked=[{"reason": "needs-decision open"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_mixed_stuck_feed_wakes_naming_only_the_ref(self):
        snap = quiet_snapshot(stuck=[{"detail": "no ref"}, {"ref": "app#9"}])
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["refs"], ["app#9"])

    def test_two_rows_of_one_kind_fire_once_with_both_refs(self):
        snap = quiet_snapshot(
            events=[event(ref="app#1"), event(ref="app#2")],
            waiting=[
                {"ref": "app#3", "stage": "sent_back", "age_s": 90000},
                {"ref": "app#4", "stage": "merging", "age_s": 95000},
            ],
            blocked=[{"ref": "app#5", "reason": "x"}, {"ref": "app#6", "reason": "y"}],
        )
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "awake")
        by_kind = {trigger["kind"]: trigger for trigger in verdict["triggers"]}
        self.assertEqual(by_kind["unresolved-events"]["refs"], ["app#1", "app#2"])
        self.assertEqual(by_kind["stale-stage"]["refs"], ["app#3", "app#4"])

    def test_every_trigger_detail_is_a_plain_string(self):
        snap = quiet_snapshot(
            events=[event(ref="app#1")],
            waiting=[{"ref": "app#2", "stage": "sent_back", "age_s": 90000}],
            stuck=[{"ref": "app#3"}],
            block={"blocked": True, "age_s": 7200},
            upgrade={"current": "1.0", "merged": "2.0"},
            designs=[{"ref": "app#6"}],
            digest_due=True,
        )
        verdict = self.wake.decide(snap)
        for trigger in verdict["triggers"]:
            with self.subTest(kind=trigger["kind"]):
                self.assertIsInstance(trigger["detail"], str)


class CheckTest(unittest.TestCase):
    def setUp(self):
        from korapy import wake

        self.wake = wake
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = tmp.name
        env = mock.patch.dict(
            os.environ,
            {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.state, "KORAPY_PROJECT": "demo"},
        )
        env.start()
        self.addCleanup(env.stop)

    def root(self):
        from korapy import coord

        return coord.project_root("demo")

    def test_the_quiet_path_exits_1_through_neither_seam(self):
        # The production read path (no canned snapshot): a default
        # remote reader added by a later ticket must break this test,
        # so the quiet path can never grow a network call unnoticed.
        import inspect

        for func in (self.wake.read_snapshot, self.wake.run_check):
            self.assertIsNone(
                inspect.signature(func).parameters["remote_fn"].default,
                f"{func.__name__} must keep remote_fn defaulting to None",
            )
        code, verdict, launched = self.wake.run_check(self.root(), launch_fn=refuse)
        self.assertEqual(code, 1)
        self.assertEqual(verdict["state"], "parked-empty")
        self.assertFalse(launched)

    def test_the_quiet_path_meets_the_per_check_budget(self):
        # Measured on the reference host while writing T1: 0.004s wall
        # and 0.4MB peak RSS growth for one quiet check. The budget
        # below (2s wall, 50MB growth) fails a quiet path that grows a
        # network or launch call unnoticed, without flaking on a slow
        # host. Every later ticket keeps this budget. It measures the
        # full production read path, so heavier local readers cannot
        # hide behind a canned snapshot.
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        start = time.monotonic()
        code, _, _ = self.wake.run_check(self.root(), launch_fn=refuse)
        elapsed = time.monotonic() - start
        growth_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 2.0, f"quiet check took {elapsed:.3f}s")
        self.assertLess(growth_kb, 50 * 1024, f"quiet check grew {growth_kb}KB")

    def test_the_awake_path_launches_once_with_the_triggers(self):
        calls = []

        def launch(verdict, root=None):
            calls.append((verdict, root))
            return {"run": "coordinator-1"}

        code, verdict, launched = self.wake.run_check(
            self.root(),
            snapshot=quiet_snapshot(events=[event()]),
            launch_fn=launch,
        )
        self.assertEqual(code, 0)
        self.assertTrue(launched)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0]["triggers"], verdict["triggers"])
        self.assertEqual(calls[0][1], self.root())

    def test_the_awake_path_without_a_launcher_records_and_exits_0(self):
        code, verdict, launched = self.wake.run_check(
            self.root(),
            snapshot=quiet_snapshot(events=[event()]),
            launch_fn=None,
        )
        self.assertEqual(code, 0)
        self.assertFalse(launched)
        self.assertEqual(verdict["state"], "awake")

    def test_the_check_writes_the_wake_state(self):
        self.wake.run_check(
            self.root(),
            snapshot=quiet_snapshot(events=[event()]),
            launch_fn=None,
        )
        state = self.wake.read_state(self.root())
        self.assertEqual(state["schema_version"], 1)
        self.assertEqual(state["verdict"]["state"], "awake")
        self.assertIn("checked_at", state)

    def test_a_first_check_starts_the_digest_cadence_quiet(self):
        code, verdict, _ = self.wake.run_check(
            self.root(),
            snapshot=quiet_snapshot(),
            launch_fn=refuse,
        )
        self.assertEqual(code, 1)
        self.assertEqual(verdict["state"], "parked-empty")
        state = self.wake.read_state(self.root())
        self.assertIsNotNone(state["last_digest_at"])

    def test_a_fired_digest_restarts_the_cadence(self):
        moment = T0
        self.wake.run_check(
            self.root(),
            now=moment,
            snapshot=quiet_snapshot(digest_due=True),
            launch_fn=None,
        )
        first = self.wake.read_state(self.root())["last_digest_at"]
        self.assertEqual(first, moment.isoformat())
        code, verdict, _ = self.wake.run_check(
            self.root(),
            now=moment,
            snapshot=quiet_snapshot(digest_due=False),
            launch_fn=refuse,
        )
        self.assertEqual(code, 1)
        kept = self.wake.read_state(self.root())["last_digest_at"]
        self.assertEqual(kept, first)

    def test_a_non_mapping_remote_reader_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            self.wake.read_snapshot(self.root(), remote_fn=lambda root: ["x"])

    def test_a_snapshot_and_a_remote_reader_together_are_refused(self):
        with self.assertRaises(ValueError):
            self.wake.run_check(
                self.root(),
                snapshot=quiet_snapshot(),
                remote_fn=refuse,
                launch_fn=refuse,
            )

    def test_a_non_mapping_fleet_reader_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            self.wake.read_snapshot(self.root(), fleet_fn=lambda root, now: ["x"])

    def test_a_missing_wake_key_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            self.wake.run_check(
                self.root(),
                resolved={"drive.stage_age_s": 60},
                launch_fn=refuse,
            )

    def test_an_unparsable_digest_stamp_refreshes_quiet(self):
        import json

        from korapy import wake as wake_mod

        root = self.root()
        moment = T0
        prior = {
            "schema_version": wake_mod.SCHEMA_VERSION,
            "checked_at": moment.isoformat(),
            "verdict": {"state": "parked-empty", "reason": "nothing to watch"},
            "last_digest_at": "2026-10-13 12:00:00",
        }
        path = wake_mod.wake_path(root)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(prior, handle)
        code, verdict, _ = self.wake.run_check(root, now=moment, launch_fn=refuse)
        self.assertEqual(code, 1)
        self.assertEqual(verdict["state"], "parked-empty")
        refreshed = self.wake.read_state(root)["last_digest_at"]
        self.assertIsNotNone(self.wake._parse_time(refreshed))

    def test_snapshot_readers_stay_injectable(self):
        seen = {}

        def events_fn(root):
            seen["events_root"] = root
            return [{"kind": "held-merge", "ref": "app#12", "evidence": "held"}]

        def fleet_fn(root, now):
            seen["fleet_root"] = root
            return {"live_agents": 1, "startable": 0}

        def remote_fn(root):
            seen["remote_root"] = root
            return {"startable": 2}

        snap = self.wake.read_snapshot(
            self.root(), events_fn=events_fn, fleet_fn=fleet_fn, remote_fn=remote_fn
        )
        self.assertEqual(seen["events_root"], self.root())
        self.assertEqual(seen["fleet_root"], self.root())
        self.assertEqual(seen["remote_root"], self.root())
        self.assertEqual(len(snap["events"]), 1)
        self.assertEqual(snap["live_agents"], 1)
        self.assertEqual(snap["startable"], 2)

    def test_a_quiet_full_read_calls_no_seam(self):
        # The production read path (no canned snapshot): the local
        # state is empty, so the check stays quiet without touching
        # the launch seam. The network side is covered structurally:
        # the read path takes no tracker or forge reader in T1, and
        # the suite guard fails any test that touches a socket.
        code, verdict, launched = self.wake.run_check(self.root(), launch_fn=refuse)
        self.assertEqual(code, 1)
        self.assertEqual(verdict["state"], "parked-empty")
        self.assertFalse(launched)

    def test_the_fleet_counts_only_live_matching_agents(self):
        from korapy import registry

        entries = [
            {"id": "a1", "pid": 101, "ticket": {"project": "demo", "repo": "app", "number": 1}},
            {"id": "a2", "pid": 102, "ticket": {"project": "demo", "repo": "app", "number": 2}},
            {"id": "a3", "pid": 103, "ticket": {"project": "other", "repo": "app", "number": 3}},
            {"id": "a4", "pid": 104, "ticket": None},
        ]
        with (
            mock.patch.object(registry, "load_all", return_value=entries),
            mock.patch.object(registry, "pid_alive", side_effect=lambda pid: pid != 102),
        ):
            fleet = self.wake._local_fleet(self.root())
        self.assertEqual(fleet, {"live_agents": 1, "startable": 0})

    def test_local_events_feed_the_snapshot(self):
        from korapy import coordevents

        coordevents.record(
            [
                {
                    "kind": "coordinator-review",
                    "ref": "app#7",
                    "evidence": "a question waits",
                    "state": "same",
                }
            ],
            root=self.root(),
        )
        snap = self.wake.read_snapshot(self.root())
        self.assertEqual(len(snap["events"]), 1)
        self.assertEqual(snap["events"][0]["ref"], "app#7")
        # The full read path with no remote seam: local events alone
        # wake, and None for the launcher records without launching.
        code, verdict, launched = self.wake.run_check(self.root(), launch_fn=None)
        self.assertEqual(code, 0)
        self.assertEqual(verdict["state"], "awake")
        self.assertFalse(launched)


class WakeSettingsTest(unittest.TestCase):
    def test_the_wake_keys_ship_with_documented_defaults(self):
        settings._load_providers()
        self.assertEqual(settings.REGISTRY["drive.stage_age_s"].default, 86400)
        self.assertEqual(settings.REGISTRY["coord.block_age_s"].default, 3600)
        self.assertEqual(settings.REGISTRY["coord.digest_every"].default, 21600)
        self.assertIn("korapy.wake", settings.PROVIDERS)

    def test_env_overrides_the_wake_keys(self):
        resolved = settings.resolve(
            env={"KORAPY_DRIVE_STAGE_AGE_S": "60", "KORAPY_COORD_BLOCK_AGE_S": "120"}
        )
        self.assertEqual(resolved["drive.stage_age_s"], 60)
        self.assertEqual(resolved["coord.block_age_s"], 120)

    def test_a_non_positive_stage_age_is_a_configuration_error(self):
        with self.assertRaises(settings.SettingsError):
            settings.resolve(env={"KORAPY_DRIVE_STAGE_AGE_S": "0"})

    def test_the_repeated_stage_age_default_agrees(self):
        from korapy import drive, wake

        self.assertEqual(wake.DEFAULT_STAGE_AGE_S, drive.DEFAULT_STAGE_AGE_S)


class WakeCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {
                "KORAPY_STATE": tmp.name,
                "KORAPY_CONFIG": tmp.name,
                "KORAPY_PROJECT": "demo",
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

    def test_check_on_a_quiet_project_exits_1(self):
        code, out, _ = self._run(["coord", "wake", "--check"])
        self.assertEqual(code, 1)
        self.assertIn("nothing to judge", out)

    def test_check_with_an_event_wakes_and_names_it(self):
        from korapy import coordevents, coord

        coordevents.record(
            [
                {
                    "kind": "coordinator-review",
                    "ref": "app#7",
                    "evidence": "a question waits",
                    "state": "same",
                }
            ],
            root=coord.project_root("demo"),
        )
        code, out, _ = self._run(["coord", "wake", "--check"])
        self.assertEqual(code, 0)
        self.assertIn("app#7", out)

    def test_wake_without_check_is_a_usage_error(self):
        code, _, err = self._run(["coord", "wake"])
        self.assertEqual(code, 4)
        self.assertIn("--check", err)


if __name__ == "__main__":
    unittest.main()
