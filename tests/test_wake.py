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
import re
import resource
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from korapy import cli, settings

WAKE_DOC = Path(__file__).resolve().parent.parent / "docs" / "29-coordinator-wake.md"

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

    def test_an_empty_and_maintainer_blocked_fleet_parks_human(self):
        snap = quiet_snapshot(
            live_agents=0,
            startable=0,
            blocked=[{"ref": "app#11", "reason": "needs-decision open"}],
        )
        verdict = self.wake.decide(snap)
        self.assertEqual(verdict["state"], "parked-human")
        self.assertIn("app#11", verdict["reason"])

    def test_nothing_anywhere_parks_empty(self):
        verdict = self.wake.decide(quiet_snapshot())
        self.assertEqual(verdict["state"], "parked-empty")

    def test_the_verdict_order_matches_the_doc(self):
        # Start from a snapshot every verdict could claim, then drop the
        # winner's facts one at a time: the winners come out in order.
        facts = {
            "events": [event()],
            "live_agents": 1,
            "blocked": [{"ref": "app#11", "reason": "needs-decision open"}],
        }
        order = [self.wake.decide(quiet_snapshot(**facts))["state"]]
        for key in list(facts):
            del facts[key]
            order.append(self.wake.decide(quiet_snapshot(**facts))["state"])
        section = WAKE_DOC.read_text(encoding="utf-8").split("\n## 5. ")[1].split("\n## ")[0]
        self.assertEqual(re.findall(r"(?m)^\d+\. `([a-z-]+)`", section), order)

    def test_the_doc_names_the_verdict_for_an_empty_and_blocked_fleet(self):
        section = WAKE_DOC.read_text(encoding="utf-8").split("\n## 5. ")[1].split("\n## ")[0]
        # The first verdict named after the case itself, whatever the wording between.
        named = re.findall(r"both empty and [^`.]*blocked[^`.]*`([a-z-]+)`", section)
        snap = quiet_snapshot(blocked=[{"ref": "app#11", "reason": "needs-decision open"}])
        self.assertEqual(named, [self.wake.decide(snap)["state"]])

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


class DecideSignalsTest(unittest.TestCase):
    """The new wake signals: agents, PRs, branch jobs and waiting tickets.

    Each signal fires once with its source and age, and stays quiet
    below its limit. Ticket 2264.
    """

    def setUp(self):
        from korapy import wake

        self.wake = wake

    def test_a_quiet_agent_past_its_limit_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(agents=[{"ref": "app#8", "quiet_s": 7200, "age_s": 8000}]),
            agent_quiet_s=1800,
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "agent-stale")
        self.assertIn("app#8", verdict["triggers"][0]["refs"])
        self.assertIn("7200", verdict["triggers"][0]["detail"])

    def test_an_agent_inside_its_quiet_limit_stays_quiet(self):
        verdict = self.wake.decide(
            quiet_snapshot(agents=[{"ref": "app#8", "quiet_s": 60, "age_s": 8000}]),
            agent_quiet_s=1800,
        )
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_pr_with_failing_checks_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                prs=[{"ref": "app#9", "checks": "failing", "age_s": 10}],
            )
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "pr-attention")
        self.assertIn("app#9", verdict["triggers"][0]["refs"])

    def test_a_pr_with_a_merge_conflict_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(prs=[{"ref": "app#9", "conflict": True, "age_s": 10}]),
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "pr-attention")

    def test_a_pr_idle_with_no_agent_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                prs=[{"ref": "app#9", "checks": "passing", "has_agent": False, "age_s": 9000}],
            ),
            pr_idle_s=7200,
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "pr-attention")

    def test_a_pr_with_a_live_agent_stays_quiet(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                prs=[{"ref": "app#9", "checks": "passing", "has_agent": True, "age_s": 9000}],
            ),
            pr_idle_s=7200,
        )
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_failed_branch_job_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(branch_jobs=[{"ref": "example/demo", "check": "tests"}]),
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "branch-red")
        self.assertIn("example/demo", verdict["triggers"][0]["detail"])

    def test_failed_branch_checks_name_each_job_with_its_run(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                branch_jobs=[
                    {
                        "ref": "example/demo ci/tests",
                        "check": "tests",
                        "workflow": "ci",
                        "head_sha": "a" * 40,
                        "run_url": "https://example.com/example/demo/actions/runs/101",
                        "conclusion": "failure",
                    },
                    {
                        "ref": "example/demo ci/lint",
                        "check": "lint",
                        "workflow": "ci",
                        "head_sha": "a" * 40,
                        "run_url": "https://example.com/example/demo/actions/runs/102",
                        "conclusion": "timed_out",
                    },
                ]
            ),
        )
        self.assertEqual(verdict["state"], "awake")
        (trigger,) = verdict["triggers"]
        self.assertEqual(trigger["kind"], "branch-red")
        self.assertEqual(
            trigger["refs"],
            ["example/demo ci/tests", "example/demo ci/lint"],
        )
        self.assertIn("example/demo ci/tests", trigger["detail"])
        self.assertIn("failure", trigger["detail"])
        self.assertIn("actions/runs/101", trigger["detail"])
        self.assertIn("aaaaaaa", trigger["detail"])

    def test_a_green_branch_stays_quiet(self):
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=[]))
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_decision_waiting_past_its_limit_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(decisions=[{"ref": "app#10", "age_s": 90000}]),
            decision_wait_s=86400,
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "decision-waiting")
        self.assertIn("app#10", verdict["triggers"][0]["refs"])

    def test_a_fresh_decision_wait_stays_quiet(self):
        verdict = self.wake.decide(
            quiet_snapshot(decisions=[{"ref": "app#10", "age_s": 60}]),
            decision_wait_s=86400,
        )
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unstarted_ticket_past_its_limit_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(unstarted=[{"ref": "app#11", "age_s": 90000}]),
            unstarted_s=86400,
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "unstarted")
        self.assertIn("app#11", verdict["triggers"][0]["refs"])

    def test_a_freshly_released_ticket_stays_quiet(self):
        verdict = self.wake.decide(
            quiet_snapshot(unstarted=[{"ref": "app#11", "age_s": 60}]),
            unstarted_s=86400,
        )
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_handled_but_unacked_event_wakes(self):
        verdict = self.wake.decide(
            quiet_snapshot(unacked=[{"ref": "app#12", "age_s": 90000}]),
            event_ack_s=86400,
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "event-unacked")
        self.assertIn("app#12", verdict["triggers"][0]["refs"])

    def test_a_recently_handled_event_stays_quiet(self):
        verdict = self.wake.decide(
            quiet_snapshot(unacked=[{"ref": "app#12", "age_s": 60}]),
            event_ack_s=86400,
        )
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unreadable_source_wakes_never_clear(self):
        verdict = self.wake.decide(
            quiet_snapshot(unreadable=[{"source": "example/demo pulls", "detail": "boom"}]),
        )
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "unreadable")
        self.assertIn("example/demo pulls", verdict["triggers"][0]["detail"])

    def test_two_stale_agents_fire_once_with_both_refs(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                agents=[
                    {"ref": "app#8", "quiet_s": 7200, "age_s": 8000},
                    {"ref": "app#9", "quiet_s": 9000, "age_s": 9500},
                ]
            ),
            agent_quiet_s=1800,
        )
        self.assertEqual(verdict["state"], "awake")
        by_kind = {trigger["kind"]: trigger for trigger in verdict["triggers"]}
        self.assertEqual(by_kind["agent-stale"]["refs"], ["app#8", "app#9"])

    def test_two_needy_prs_fire_once_with_both_refs(self):
        verdict = self.wake.decide(
            quiet_snapshot(
                prs=[
                    {"ref": "app#9", "checks": "failing", "age_s": 10},
                    {"ref": "app#10", "conflict": True, "age_s": 10},
                ]
            ),
        )
        self.assertEqual(verdict["state"], "awake")
        by_kind = {trigger["kind"]: trigger for trigger in verdict["triggers"]}
        self.assertEqual(by_kind["pr-attention"]["refs"], ["app#9", "app#10"])

    def test_every_signal_kind_fires_once_in_order(self):
        snap = quiet_snapshot(
            events=[event(ref="app#1")],
            waiting=[{"ref": "app#2", "stage": "sent_back", "age_s": 90000}],
            stuck=[{"ref": "app#3"}],
            block={"blocked": True, "age_s": 7200},
            upgrade={"current": "1.0", "merged": "2.0"},
            designs=[{"ref": "app#6"}],
            digest_due=True,
            agents=[{"ref": "agent-1", "quiet_s": 7200, "age_s": 8000}],
            prs=[{"ref": "app#9", "checks": "failing", "age_s": 10}],
            branch_jobs=[{"ref": "example/demo", "check": "tests"}],
            decisions=[{"ref": "app#10", "age_s": 90000}],
            unstarted=[{"ref": "app#11", "age_s": 90000}],
            unacked=[{"ref": "app#12", "age_s": 90000}],
            unreadable=[{"source": "example/demo branch", "detail": "boom"}],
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
                "agent-stale",
                "pr-attention",
                "branch-red",
                "decision-waiting",
                "unstarted",
                "event-unacked",
                "unreadable",
            ],
        )


class RemoteReadersTest(unittest.TestCase):
    """The tracker and forge seams behind the new signals.

    Fakes at both seams: one firing and one quiet case per signal, and
    an unreachable remote reads as unreadable, never as clear.
    Ticket 2264.
    """

    def setUp(self):
        from korapy import wake

        self.wake = wake

    def _tracker(self, index):
        from korapy.tracker import PullsIndex

        class FakeTracker:
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                if isinstance(index, Exception):
                    raise index
                return PullsIndex(by_issue=index, calls=1, complete=True)

        return FakeTracker()

    def _forge(self, prs=None, green=True):
        from korapy import forge as forge_iface

        class FakeForge:
            def pull_request(self, repo, number):
                if isinstance(prs, Exception):
                    raise prs
                assert isinstance(prs, dict)
                return prs[(repo, number)]

            def default_branch_green(self, repo):
                if isinstance(green, Exception):
                    raise green
                return green

        return FakeForge()

    def _checking_forge(self, green, checks):
        """A forge double with the per-job `branch_checks` enumeration."""

        class CheckingForge:
            def default_branch_green(self, repo, _green=green):
                if isinstance(_green, Exception):
                    raise _green
                return _green

            def branch_checks(self, repo, _checks=checks):
                if isinstance(_checks, Exception):
                    raise _checks
                return _checks

        return CheckingForge()

    def _branch_check(
        self,
        workflow="ci",
        check="tests",
        conclusion="failure",
        head_sha="a" * 40,
        run_id=101,
    ):
        from korapy import forge as forge_iface

        return forge_iface.BranchCheck(
            repo="example/demo",
            head_sha=head_sha,
            workflow=workflow,
            check=check,
            conclusion=conclusion,
            run_url=f"https://example.com/example/demo/actions/runs/{run_id}",
            run_id=run_id,
            completed_at="2026-12-01T00:00:00+00:00",
        )

    def _branch_checks(self, checks, complete=True):
        from korapy import forge as forge_iface

        return forge_iface.BranchChecks(checks=tuple(checks), complete=complete)

    def test_a_failing_pr_read_through_the_seams_fires(self):
        from korapy import forge as forge_iface

        pr = forge_iface.PullRequest(
            repo="example/demo",
            number=9,
            state="open",
            base_ref="main",
            base_sha="a" * 40,
            head_ref="feat/x",
            head_sha="b" * 40,
            author="app",
            from_fork=False,
            labels=(),
            checks_state="failing",
            merge_sha=None,
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({9: [self._pr_item(9)]}),
            forge_factory=lambda repo: self._forge(prs={("example/demo", 9): pr}),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(len(partial["prs"]), 1)
        self.assertEqual(partial["prs"][0]["ref"], "example/demo#9")
        self.assertEqual(partial["prs"][0]["checks"], "failing")
        self.assertEqual(partial["unreadable"], [])

    def test_an_idle_pr_with_no_agent_and_no_claim_fires(self):
        from korapy import forge as forge_iface
        from korapy.tracker import TrackerItem

        pr = forge_iface.PullRequest(
            repo="example/demo",
            number=9,
            state="open",
            base_ref="main",
            base_sha="a" * 40,
            head_ref="feat/x",
            head_sha="b" * 40,
            author="app",
            from_fork=False,
            labels=(),
            checks_state="passing",
            merge_sha=None,
        )
        item = TrackerItem(
            repo="example/demo",
            number=9,
            kind="pr",
            title="change",
            body="",
            state="open",
            author="app",
            labels=(),
            priority="",
            assignees=(),
            url="https://example.com/example/demo/pull/9",
            updated_at=1000000.0 - 9000,
            from_fork=False,
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({9: [item]}),
            forge_factory=lambda repo: self._forge(prs={("example/demo", 9): pr}),
            store_fn=lambda: [],
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(len(partial["prs"]), 1)
        self.assertFalse(partial["prs"][0]["has_agent"])
        verdict = self.wake.decide(quiet_snapshot(prs=partial["prs"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "pr-attention")

    def test_a_board_claimed_ticket_counts_as_attended(self):
        # A worker unit can hold a ticket the registry never
        # recorded: the persisting board claim reads as attended, so
        # the idle pull request stays quiet with no registry row.
        from korapy import board
        from korapy import forge as forge_iface
        from korapy.tracker import TrackerItem

        pr = forge_iface.PullRequest(
            repo="example/demo",
            number=9,
            state="open",
            base_ref="main",
            base_sha="a" * 40,
            head_ref="feat/x",
            head_sha="b" * 40,
            author="app",
            from_fork=False,
            labels=(),
            checks_state="passing",
            merge_sha=None,
        )
        item = TrackerItem(
            repo="example/demo",
            number=9,
            kind="pr",
            title="change",
            body="",
            state="open",
            author="app",
            labels=(),
            priority="",
            assignees=(),
            url="https://example.com/example/demo/pull/9",
            updated_at=1000000.0 - 9000,
            from_fork=False,
        )
        claimed = board.Item(
            repo="example/demo",
            number=9,
            labels=["ready"],
            state="open",
            agent="worker-1",
            tracker_updated_at=1000000.0 - 60,
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({9: [item]}),
            forge_factory=lambda repo: self._forge(prs={("example/demo", 9): pr}),
            store_fn=lambda: [claimed],
            live_keys=set(),
            ready_label="ready",
            hold_label="hold",
            now=1000000.0,
        )
        self.assertEqual(len(partial["prs"]), 1)
        self.assertTrue(partial["prs"][0]["has_agent"])
        self.assertEqual(partial["unstarted"], [])
        verdict = self.wake.decide(quiet_snapshot(prs=partial["prs"]))
        self.assertEqual(verdict["state"], "parked-empty")

    def test_a_green_pr_with_an_agent_stays_quiet(self):
        from korapy import forge as forge_iface

        pr = forge_iface.PullRequest(
            repo="example/demo",
            number=9,
            state="open",
            base_ref="main",
            base_sha="a" * 40,
            head_ref="feat/x",
            head_sha="b" * 40,
            author="app",
            from_fork=False,
            labels=(),
            checks_state="passing",
            merge_sha=None,
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({9: [self._pr_item(9)]}),
            forge_factory=lambda repo: self._forge(prs={("example/demo", 9): pr}),
            live_keys={("example/demo", 9)},
            now=1000000.0,
        )
        self.assertEqual(len(partial["prs"]), 1)
        self.assertTrue(partial["prs"][0]["has_agent"])
        self.assertEqual(partial["unreadable"], [])
        verdict = self.wake.decide(quiet_snapshot(prs=partial["prs"]))
        self.assertEqual(verdict["state"], "parked-empty")

    def test_an_unreachable_tracker_reads_unreadable_never_clear(self):
        from korapy.tracker import TrackerError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker(TrackerError("down")),
            forge_factory=lambda repo: self._forge(),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["prs"], [])
        self.assertEqual(partial["branch_jobs"], [])
        self.assertTrue(partial["unreadable"])
        self.assertIn("example/demo", partial["unreadable"][0]["source"])

    def test_an_unreachable_forge_pr_reads_unreadable(self):
        from korapy.forge import ForgeError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({9: [self._pr_item(9)]}),
            forge_factory=lambda repo: self._forge(prs=ForgeError("down")),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["prs"], [])
        self.assertTrue([row for row in partial["unreadable"] if "example/demo#9" in row["source"]])

    def test_a_red_branch_read_through_the_seam_fires(self):
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._forge(green=False),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(len(partial["branch_jobs"]), 1)
        self.assertEqual(partial["branch_jobs"][0]["ref"], "example/demo")

    def test_a_red_branch_row_carries_its_source_and_age(self):
        # The forge seam reports only green or red, so the row names
        # its repository and stamps the read itself fresh; the
        # verdict still fires with no age limit.
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._forge(green=False),
            live_keys=set(),
            now=1000000.0,
        )
        (row,) = partial["branch_jobs"]
        self.assertEqual(row["ref"], "example/demo")
        self.assertEqual(row["age_s"], 0.0)
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "branch-red")

    def test_a_green_branch_stays_quiet(self):
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._forge(green=True),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["branch_jobs"], [])
        self.assertEqual(partial["unreadable"], [])

    def test_a_running_branch_stays_quiet(self):
        from korapy import forge as forge_iface

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._forge(green=forge_iface.RUNNING),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["branch_jobs"], [])
        self.assertEqual(partial["unreadable"], [])

    def test_a_red_branch_unreachable_reads_unreadable(self):
        from korapy.forge import ForgeError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._forge(green=ForgeError("down")),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["branch_jobs"], [])
        self.assertTrue(partial["unreadable"])

    def test_a_red_branch_with_failing_jobs_names_each_job(self):
        checks = self._branch_checks(
            [
                self._branch_check(workflow="ci", check="tests", run_id=101),
                self._branch_check(workflow="ci", check="lint", conclusion="timed_out", run_id=102),
            ]
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, checks),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["unreadable"], [])
        by_check = {row["check"]: row for row in partial["branch_jobs"]}
        self.assertEqual(sorted(by_check), ["lint", "tests"])
        row = by_check["tests"]
        self.assertEqual(row["workflow"], "ci")
        self.assertEqual(row["head_sha"], "a" * 40)
        self.assertEqual(row["run_url"], "https://example.com/example/demo/actions/runs/101")
        self.assertEqual(row["conclusion"], "failure")
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")
        (trigger,) = verdict["triggers"]
        self.assertEqual(trigger["kind"], "branch-red")
        self.assertIn("example/demo ci/tests", trigger["detail"])
        self.assertIn("example/demo ci/lint", trigger["detail"])
        self.assertIn("actions/runs/101", trigger["detail"])
        self.assertNotIn("default-branch", trigger["detail"])

    def test_a_red_branch_with_same_job_name_across_workflows_names_both(self):
        checks = self._branch_checks(
            [
                self._branch_check(workflow="ci-a", check="tests", run_id=101),
                self._branch_check(workflow="ci-b", check="tests", run_id=202),
            ]
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, checks),
            live_keys=set(),
            now=1000000.0,
        )
        refs = sorted(row["ref"] for row in partial["branch_jobs"])
        self.assertEqual(refs, ["example/demo ci-a/tests", "example/demo ci-b/tests"])
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertIn("ci-a/tests", verdict["triggers"][0]["detail"])
        self.assertIn("ci-b/tests", verdict["triggers"][0]["detail"])

    def test_a_status_red_branch_with_no_failed_jobs_falls_back_to_the_repo_row(self):
        checks = self._branch_checks([])
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, checks),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["unreadable"], [])
        (row,) = partial["branch_jobs"]
        self.assertEqual(row["ref"], "example/demo")
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "branch-red")

    def test_a_truncated_branch_listing_reads_unreadable_with_red_seen_so_far(self):
        checks = self._branch_checks(
            [self._branch_check(workflow="ci", check="tests", run_id=101)],
            complete=False,
        )
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, checks),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(len(partial["branch_jobs"]), 1)
        self.assertTrue([row for row in partial["unreadable"] if "truncated" in row["detail"]])
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")

    def test_a_truncated_branch_listing_with_no_rows_seen_still_falls_back(self):
        checks = self._branch_checks([], complete=False)
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, checks),
            live_keys=set(),
            now=1000000.0,
        )
        (row,) = partial["branch_jobs"]
        self.assertEqual(row["ref"], "example/demo")
        self.assertTrue([row for row in partial["unreadable"] if "truncated" in row["detail"]])
        verdict = self.wake.decide(quiet_snapshot(branch_jobs=partial["branch_jobs"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["kind"], "branch-red")

    def test_a_failed_branch_enumeration_keeps_the_proven_red_row(self):
        from korapy.forge import ForgeError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(False, ForgeError("down")),
            live_keys=set(),
            now=1000000.0,
        )
        (row,) = partial["branch_jobs"]
        self.assertEqual(row["ref"], "example/demo")
        self.assertTrue(partial["unreadable"])

    def test_a_green_branch_never_lists_jobs(self):
        from korapy.forge import ForgeError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: self._tracker({}),
            forge_factory=lambda repo: self._checking_forge(
                True, ForgeError("must not enumerate a green branch")
            ),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["branch_jobs"], [])
        self.assertEqual(partial["unreadable"], [])

    def test_needs_decision_and_unstarted_come_from_the_store(self):
        from korapy import board

        now = 1000000.0
        items = [
            board.Item(
                repo="example/demo",
                number=10,
                labels=["needs-decision"],
                state="open",
                tracker_updated_at=now - 90000,
            ),
            board.Item(
                repo="example/demo",
                number=11,
                labels=["ready"],
                state="open",
                tracker_updated_at=now - 90000,
            ),
            board.Item(
                repo="example/demo",
                number=12,
                labels=["ready"],
                state="open",
                tracker_updated_at=now - 60,
            ),
        ]
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            store_fn=lambda: items,
            live_keys=set(),
            ready_label="ready",
            hold_label="hold",
            now=now,
        )
        self.assertEqual([row["ref"] for row in partial["decisions"]], ["example/demo#10"])
        by_ref = {row["ref"]: row for row in partial["unstarted"]}
        self.assertEqual(sorted(by_ref), ["example/demo#11", "example/demo#12"])
        self.assertGreater(by_ref["example/demo#11"]["age_s"], 80000)
        # The young row rides along with its age; `decide` applies the limit.
        verdict = self.wake.decide(quiet_snapshot(unstarted=partial["unstarted"]))
        self.assertEqual(verdict["state"], "awake")
        self.assertEqual(verdict["triggers"][0]["refs"], ["example/demo#11"])

    def test_held_and_claimed_tickets_never_count_as_unstarted(self):
        from korapy import board

        now = 1000000.0
        items = [
            board.Item(
                repo="example/demo",
                number=11,
                labels=["ready", "hold"],
                state="open",
                tracker_updated_at=now - 90000,
            ),
            board.Item(
                repo="example/demo",
                number=13,
                labels=["ready"],
                state="open",
                agent="agent-1",
                tracker_updated_at=now - 90000,
            ),
        ]
        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            store_fn=lambda: items,
            live_keys=set(),
            ready_label="ready",
            hold_label="hold",
            now=now,
        )
        self.assertEqual(partial["unstarted"], [])

    def test_an_unreadable_store_reads_unreadable(self):
        from korapy.board import StoreError

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            store_fn=_raise(StoreError("corrupt")),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertTrue(partial["unreadable"])

    def test_a_truncated_listing_reads_unreadable_never_clear(self):
        from korapy.tracker import PullsIndex

        class TruncatedTracker:
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                return PullsIndex(by_issue={}, calls=1, complete=False)

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: TruncatedTracker(),
            forge_factory=lambda repo: self._forge(green=True),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(partial["prs"], [])
        self.assertEqual(partial["branch_jobs"], [])
        self.assertTrue([row for row in partial["unreadable"] if "truncated" in row["detail"]])

    def test_pulls_past_the_cap_read_unreadable(self):
        from korapy import forge as forge_iface
        from korapy.tracker import PullsIndex

        by_issue = {number: [self._pr_item(number)] for number in range(1, 22)}
        prs = {
            ("example/demo", number): forge_iface.PullRequest(
                repo="example/demo",
                number=number,
                state="open",
                base_ref="main",
                base_sha="a" * 40,
                head_ref="feat/x",
                head_sha="b" * 40,
                author="app",
                from_fork=False,
                labels=(),
                checks_state="passing",
                merge_sha=None,
            )
            for number in range(1, 22)
        }

        class CappedTracker:
            def pulls_index(self, repo, max_calls, *, merged_since=None):
                return PullsIndex(by_issue=by_issue, calls=1, complete=True)

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=lambda repo: CappedTracker(),
            forge_factory=lambda repo: self._forge(prs=prs, green=True),
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(len(partial["prs"]), self.wake.PRS_PER_REPO_CAP)
        self.assertTrue([row for row in partial["unreadable"] if "cap" in row["detail"]])

    def test_each_factory_builds_once_per_repo(self):
        calls = {"tracker": 0, "forge": 0}

        def tracker_factory(repo):
            calls["tracker"] += 1
            return self._tracker({})

        def forge_factory(repo):
            calls["forge"] += 1
            return self._forge(green=True)

        partial = self.wake.read_remote(
            None,
            ["example/demo"],
            tracker_factory=tracker_factory,
            forge_factory=forge_factory,
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual(calls, {"tracker": 1, "forge": 1})
        self.assertEqual(partial["unreadable"], [])

    def test_handled_but_unacked_events_come_from_the_queue(self):
        rows = [
            {
                "id": "a" * 8,
                "kind": "held-merge",
                "ref": "app#12",
                "resolved_at": "2026-10-13T12:00:00+00:00",
                "resolved_by": "gone",
            },
            {
                "id": "b" * 8,
                "kind": "held-merge",
                "ref": "app#13",
                "resolved_at": "2026-10-13T12:00:00+00:00",
                "resolved_by": "ack",
            },
        ]
        partial = self.wake.read_remote(
            None,
            [],
            events_fn=lambda: rows,
            live_keys=set(),
            now=1000000.0,
        )
        self.assertEqual([row["ref"] for row in partial["unacked"]], ["app#12"])

    def _pr_item(self, number):
        from korapy.tracker import TrackerItem

        return TrackerItem(
            repo="example/demo",
            number=number,
            kind="pr",
            title="change",
            body="",
            state="open",
            author="app",
            labels=(),
            priority="",
            assignees=(),
            url="https://example.com/example/demo/pull/9",
            updated_at=999940.0,
            from_fork=False,
        )


def _raise(err):
    def _fn():
        raise err

    return _fn


class WakeSignalSettingsTest(unittest.TestCase):
    def setUp(self):
        from korapy import settings

        self.settings = settings

    def test_the_signal_keys_ship_with_documented_defaults(self):
        self.settings._load_providers()
        self.assertEqual(self.settings.REGISTRY["coord.agent_quiet_s"].default, 1800)
        self.assertEqual(self.settings.REGISTRY["coord.pr_idle_s"].default, 7200)
        self.assertEqual(self.settings.REGISTRY["coord.decision_wait_s"].default, 86400)
        self.assertEqual(self.settings.REGISTRY["coord.unstarted_s"].default, 86400)
        self.assertEqual(self.settings.REGISTRY["coord.event_ack_s"].default, 86400)

    def test_env_overrides_the_signal_keys(self):
        resolved = self.settings.resolve(
            env={
                "KORAPY_COORD_AGENT_QUIET_S": "60",
                "KORAPY_COORD_PR_IDLE_S": "120",
                "KORAPY_COORD_DECISION_WAIT_S": "120",
                "KORAPY_COORD_UNSTARTED_S": "120",
                "KORAPY_COORD_EVENT_ACK_S": "120",
            }
        )
        self.assertEqual(resolved["coord.agent_quiet_s"], 60)
        self.assertEqual(resolved["coord.pr_idle_s"], 120)
        self.assertEqual(resolved["coord.decision_wait_s"], 120)
        self.assertEqual(resolved["coord.unstarted_s"], 120)
        self.assertEqual(resolved["coord.event_ack_s"], 120)


class RunCheckSignalsTest(unittest.TestCase):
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

    def test_a_snapshot_and_a_tracker_reader_together_are_refused(self):
        with self.assertRaises(ValueError):
            self.wake.run_check(
                self.root(),
                snapshot=quiet_snapshot(),
                tracker_factory=lambda repo: None,
                launch_fn=refuse,
            )

    def test_a_firing_remote_signal_wakes_with_its_evidence(self):
        code, verdict, launched = self.wake.run_check(
            self.root(),
            tracker_factory=lambda repo: None,
            forge_factory=lambda repo: None,
            store_fn=lambda: [],
            events_fn=lambda: [],
            agent_rows_fn=lambda root, now: [{"ref": "agent-1", "quiet_s": 7200, "age_s": 8000}],
            launch_fn=None,
        )
        self.assertEqual(code, 0)
        self.assertEqual(verdict["state"], "awake")
        kinds = [trigger["kind"] for trigger in verdict["triggers"]]
        self.assertIn("agent-stale", kinds)
        self.assertFalse(launched)

    def test_an_unreadable_remote_signal_wakes(self):
        from korapy.board import StoreError

        code, verdict, _ = self.wake.run_check(
            self.root(),
            store_fn=_raise(StoreError("corrupt")),
            launch_fn=None,
        )
        self.assertEqual(code, 0)
        self.assertEqual(verdict["state"], "awake")
        kinds = [trigger["kind"] for trigger in verdict["triggers"]]
        self.assertIn("unreadable", kinds)

    def test_one_check_loads_the_registry_once(self):
        # The fleet count, the agent rows and the live-ticket keys
        # share one registry read, so a mid-check start or death
        # never shows a split view for one window.
        from korapy import registry

        calls = []

        def counting():
            calls.append(1)
            return []

        with mock.patch.object(registry, "load_all", side_effect=counting):
            code, verdict, _ = self.wake.run_check(self.root(), launch_fn=refuse)
        self.assertEqual(code, 1)
        self.assertEqual(verdict["state"], "parked-empty")
        self.assertEqual(calls, [1])


class AgentRowsTest(unittest.TestCase):
    """The agent liveness behind the stale-agent signal.

    One shared predicate with the fleet count: unticketed, ended and
    foreign entries never list, and a project-tagged entry without a
    repo and number lists under its agent id.
    """

    def setUp(self):
        from korapy import wake

        self.wake = wake
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"KORAPY_STATE": tmp.name, "KORAPY_CONFIG": tmp.name, "KORAPY_PROJECT": "demo"},
        )
        env.start()
        self.addCleanup(env.stop)

    def root(self):
        from korapy import coord

        return coord.project_root("demo")

    def test_unticketed_ended_and_foreign_entries_never_list(self):
        from korapy import registry

        now = 1000000.0
        entries = [
            {
                "id": "live",
                "pid": 101,
                "ticket": {"project": "demo", "repo": "app", "number": 1},
                "started_at": now - 8000,
                "last_seen": now - 7200,
            },
            {"id": "unticketed", "pid": 102, "ticket": None, "last_seen": now - 7200},
            {
                "id": "ended",
                "pid": 103,
                "ticket": {"project": "demo", "repo": "app", "number": 2},
                "ended_at": now - 10,
                "last_seen": now - 7200,
            },
            {
                "id": "foreign",
                "pid": 104,
                "ticket": {"project": "other", "repo": "app", "number": 3},
                "last_seen": now - 7200,
            },
            {
                "id": "repoless",
                "pid": 105,
                "ticket": {"project": "demo"},
                "started_at": now - 8000,
                "last_seen": now - 7200,
            },
        ]
        with (
            mock.patch.object(registry, "load_all", return_value=entries),
            mock.patch.object(registry, "pid_alive", return_value=True),
        ):
            rows = self.wake._agent_rows_fn(self.root(), now)
            self.assertEqual(
                [(row["ref"], row["quiet_s"], row["age_s"]) for row in rows],
                [("app#1", 7200.0, 8000.0), ("agent:repoless", 7200.0, 8000.0)],
            )

    def test_preloaded_entries_skip_the_registry_reload(self):
        from korapy import registry

        now = 1000000.0
        entries = [
            {
                "id": "live",
                "pid": 101,
                "ticket": {"project": "demo", "repo": "app", "number": 1},
                "started_at": now - 8000,
                "last_seen": now - 60,
            },
        ]

        def _reloaded():
            raise AssertionError("registry reloaded")

        with (
            mock.patch.object(registry, "load_all", side_effect=_reloaded),
            mock.patch.object(registry, "pid_alive", return_value=True),
        ):
            fleet = self.wake._local_fleet(self.root(), entries=entries)
            rows = self.wake._agent_rows_fn(self.root(), now, entries=entries)
            keys = self.wake._live_ticket_keys(self.root(), entries=entries)
        self.assertEqual(fleet, {"live_agents": 1, "startable": 0})
        self.assertEqual([row["ref"] for row in rows], ["app#1"])
        self.assertEqual(keys, {("app", 1)})

    def test_an_ended_entry_with_a_live_pid_stays_out_of_the_fleet_count(self):
        from korapy import registry

        entries = [
            {
                "id": "ended",
                "pid": 103,
                "ticket": {"project": "demo", "repo": "app", "number": 2},
                "ended_at": 999990.0,
            },
        ]
        with (
            mock.patch.object(registry, "load_all", return_value=entries),
            mock.patch.object(registry, "pid_alive", return_value=True),
        ):
            self.assertEqual(
                self.wake._local_fleet(self.root()), {"live_agents": 0, "startable": 0}
            )


class ProductionScopeTest(unittest.TestCase):
    """The production repo scope behind `run_check`'s discovery.

    Fakes behind the project, settings and factory seams: an
    unregistered project has no scope, a registered one wires one
    factory per repo, and anything unreadable reads as notices.
    """

    def setUp(self):
        from korapy import wake

        self.wake = wake

    def project(self, name="demo", root="/ops/demo"):
        from korapy import projects

        return projects.Project(name=name, unit_prefix="demo-", root=root)

    def test_an_unregistered_project_has_no_scope(self):
        with mock.patch("korapy.projects.load_all", return_value=[self.project("other")]):
            repos, tracker_factory, forge_factory, notices = self.wake.production_scope(
                "/state/projects/demo"
            )
        self.assertEqual((repos, tracker_factory, forge_factory, notices), ((), None, None, []))

    def test_a_registered_project_wires_one_factory_per_repo(self):
        with (
            mock.patch("korapy.projects.load_all", return_value=[self.project("demo")]),
            mock.patch("korapy.drive.driven_repos", return_value=frozenset({"example/demo"})),
            mock.patch("korapy.syncli.root_short_map", return_value={"short": "example/demo"}),
            mock.patch("korapy.trackers.setup_entry", return_value="entry"),
            mock.patch("korapy.trackers.setup_tracker", return_value="tracker"),
            mock.patch("korapy.drivehub.in_pass_forge", return_value="forge"),
        ):
            repos, tracker_factory, forge_factory, notices = self.wake.production_scope(
                "/state/projects/demo"
            )
            self.assertEqual(repos, ["example/demo"])
            self.assertEqual(notices, [])
            assert tracker_factory is not None
            assert forge_factory is not None
            self.assertEqual(tracker_factory("example/demo"), "tracker")
            self.assertEqual(forge_factory("example/demo"), "forge")

    def test_a_broken_setup_reads_as_notices_never_raises(self):
        with (
            mock.patch("korapy.projects.load_all", return_value=[self.project("demo")]),
            mock.patch("korapy.drive.driven_repos", return_value=frozenset({"example/demo"})),
            mock.patch("korapy.syncli.root_short_map", return_value={"short": "example/demo"}),
            mock.patch("korapy.trackers.setup_entry", side_effect=ValueError("no such repo")),
            mock.patch("korapy.drivehub.in_pass_forge", return_value="forge"),
        ):
            repos, tracker_factory, forge_factory, notices = self.wake.production_scope(
                "/state/projects/demo"
            )
        self.assertEqual(repos, [])
        self.assertIsNone(tracker_factory)
        self.assertIsNone(forge_factory)
        self.assertTrue(notices)

    def test_a_broken_repo_map_reads_as_a_notice_never_raises(self):
        # A bad repo config must wake the check as unreadable, never
        # exit the check with a configuration error.
        with (
            mock.patch("korapy.projects.load_all", return_value=[self.project("demo")]),
            mock.patch("korapy.drive.driven_repos", return_value=frozenset({"example/demo"})),
            mock.patch(
                "korapy.syncli.root_short_map",
                side_effect=settings.SettingsError("bad repo"),
            ),
            mock.patch("korapy.drivehub.in_pass_forge", return_value="forge"),
        ):
            repos, tracker_factory, forge_factory, notices = self.wake.production_scope(
                "/state/projects/demo"
            )
        self.assertEqual(repos, [])
        self.assertIsNone(tracker_factory)
        self.assertIsNone(forge_factory)
        self.assertTrue([row for row in notices if "demo map" in row["source"]])

    def test_an_unreadable_registry_reads_as_a_notice(self):
        from korapy import projects

        with mock.patch("korapy.projects.load_all", side_effect=projects.ProjectsError("gone")):
            repos, tracker_factory, forge_factory, notices = self.wake.production_scope(
                "/state/projects/demo"
            )
        self.assertEqual(repos, ())
        self.assertIsNone(tracker_factory)
        self.assertIsNone(forge_factory)
        self.assertTrue(notices)


if __name__ == "__main__":
    unittest.main()
