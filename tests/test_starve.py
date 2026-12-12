"""The fleet starvation watchdog: verdict, pass log, episodes and the announce path.

Everything runs against fakes at the seams: plain record dicts and a
fake clock for the pure core, temporary files for the pass log and the
episode state, and a recording `send` for the notifier. No network, no
systemd, no real state dir.
"""

import io
import json
import os
import tempfile
import unittest

from korapy import admission, drive, drivestate, resources, starve


def record(
    startable,
    live,
    cap=4,
    causes=None,
    at=1000.0,
    started=0,
    seen=None,
    paused=None,
):
    """One pass-log line: the numbers the verdict reads."""
    return {
        "at": at,
        "seen": seen if seen is not None else startable,
        "startable": startable,
        "started": started,
        "live": live,
        "cap": cap,
        "requests_spent": None,
        "requests_cap": None,
        "causes": dict(causes or {}),
        "paused": paused,
    }


def pressure(startable=2, live=0, cap=4, cause="day-cap", at=1000.0):
    """One pressuring pass line dominated by `cause`."""
    return record(startable, live, cap=cap, causes={cause: 2}, at=at)


class VerdictTest(unittest.TestCase):
    def test_no_records_is_idle_ok(self):
        self.assertEqual(starve.verdict([], passes=3), ("idle-ok", None))

    def test_fewer_records_than_passes_is_idle_ok(self):
        records = [pressure(at=1000.0), pressure(at=2000.0)]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))

    def test_three_pressuring_passes_are_starved(self):
        records = [pressure(at=1000.0), pressure(at=2000.0), pressure(at=3000.0)]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "day-cap"))

    def test_a_quiet_pass_breaks_the_run(self):
        records = [
            pressure(at=1000.0),
            pressure(at=2000.0),
            record(0, 0, cap=4, at=3000.0),
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))

    def test_a_caught_up_pass_breaks_the_run(self):
        records = [
            pressure(at=1000.0),
            pressure(at=2000.0),
            record(2, 2, cap=4, causes={"day-cap": 1}, at=3000.0),
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))

    def test_live_at_cap_is_not_pressure(self):
        records = [record(5, 4, cap=4, causes={"load": 3}, at=float(1000 + n)) for n in range(3)]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))

    def test_a_missing_cap_reads_as_room(self):
        records = [record(2, 1, cap=None, causes={"load": 1}, at=float(1000 + n)) for n in range(3)]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "load"))

    def test_a_zero_cap_is_a_deliberate_idle_fleet(self):
        records = [record(2, 0, cap=0, causes={"load": 1}, at=float(1000 + n)) for n in range(3)]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))

    def test_passes_is_configurable(self):
        records = [pressure(at=1000.0), pressure(at=2000.0)]
        self.assertEqual(starve.verdict(records, passes=2), ("starved", "day-cap"))

    def test_only_the_trailing_window_counts(self):
        records = [
            record(0, 0, cap=4, at=500.0),
            pressure(at=1000.0),
            pressure(at=2000.0),
            pressure(at=3000.0),
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "day-cap"))

    def test_a_paused_pass_counts_as_pressure(self):
        records = [
            pressure(at=1000.0),
            pressure(at=2000.0),
            record(2, 0, cap=4, causes={"pause": 1}, paused="operator hold", at=3000.0),
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "day-cap"))

    def test_a_paused_idle_fleet_is_idle_ok(self):
        records = [
            record(0, 0, cap=4, causes={"pause": 1}, paused="operator hold", at=float(1000 + n))
            for n in range(3)
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("idle-ok", None))


class DominantCauseTest(unittest.TestCase):
    def test_each_named_cause_can_dominate(self):
        for cause in starve.CAUSES:
            with self.subTest(cause=cause):
                records = [pressure(cause=cause, at=float(1000 + n)) for n in range(3)]
                self.assertEqual(starve.verdict(records, passes=3), ("starved", cause))

    def test_the_largest_count_wins(self):
        records = [
            record(2, 0, cap=4, causes={"quota": 5, "load": 1}, at=1000.0),
            record(2, 0, cap=4, causes={"quota": 1}, at=2000.0),
            record(2, 0, cap=4, causes={"load": 1}, at=3000.0),
        ]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "quota"))

    def test_ties_follow_the_ticket_order(self):
        records = [
            record(2, 0, cap=4, causes={"load": 1, "quota": 1}, at=float(1000 + n))
            for n in range(3)
        ]
        verdict, cause = starve.verdict(records, passes=3)
        self.assertEqual(verdict, "starved")
        self.assertEqual(cause, "quota")

    def test_empty_causes_read_as_no_eligible_work(self):
        records = [record(2, 0, cap=4, at=float(1000 + n)) for n in range(3)]
        self.assertEqual(starve.verdict(records, passes=3), ("starved", "no-eligible-work"))


class ClassifyRefusalTest(unittest.TestCase):
    def test_day_cap(self):
        self.assertEqual(starve.classify_refusal("cap", "app#7: day cap reached"), "day-cap")

    def test_quota(self):
        self.assertEqual(
            starve.classify_refusal("quota", "app#7: quota refuses role 'worker': skipped"),
            "quota",
        )

    def test_project_ceiling(self):
        self.assertEqual(starve.classify_refusal(admission.PROJECT_CEILING, "refused"), "ceiling")

    def test_repo_cap(self):
        self.assertEqual(starve.classify_refusal(admission.REPO_CAP, "refused"), "ceiling")

    def test_total_full_is_host_load(self):
        self.assertEqual(starve.classify_refusal(admission.TOTAL_FULL, "host full"), "load")

    def test_reserve_is_host_load(self):
        self.assertEqual(starve.classify_refusal(admission.RESERVE, "reserve"), "load")

    def test_load_factor_refusal_is_host_load(self):
        reason = admission.load_refusal(2.5, 1.2, described="start blue app#7")
        self.assertIsNotNone(reason)
        self.assertEqual(starve.classify_refusal(admission.LOAD, reason), "load")

    def test_load_fix_names_waiting_for_the_load_to_drop(self):
        self.assertIn("load to drop", starve.fix_for("load"))

    def test_a_lost_race_is_not_capacity(self):
        self.assertIsNone(starve.classify_refusal("claim", "app#7: already claimed"))
        # The launch path reports a lost race with its own note: pin the
        # real wording through the real builder, so a reword there fails
        # here instead of silently misclassifying.
        _unit, note, code, _blocked, race = drive._start_unit(
            _exists_launcher,
            project="blue",
            repo="app",
            number=7,
            kind="start",
            agent="drive-host-1",
            title="Title",
            now=1000.0,
        )
        self.assertTrue(race)
        self.assertEqual(code, "launch")
        self.assertIsNone(starve.classify_refusal(code, note))

    def test_launch_saturated_pressure_is_load(self):
        reason = "launch blue/worker refused: host saturated (load 9.0): launches wait"
        self.assertEqual(starve.classify_refusal("launch", reason), "load")

    def test_launch_disk_pressure_is_load(self):
        reason = "disk critically low, try later: /srv has 1 GB free"
        self.assertEqual(starve.classify_refusal("launch", reason), "load")

    def test_launch_over_share_is_share(self):
        reason = "launch blue/worker refused: blue over its 200 cpu_m share (floor 100)"
        self.assertEqual(starve.classify_refusal("launch", reason), "share")

    def test_launch_host_full_is_load(self):
        reason = "launch blue/worker refused: host full for cpu_m"
        self.assertEqual(starve.classify_refusal("launch", reason), "load")

    def test_launch_ceiling_is_ceiling(self):
        reason = "launch blue/worker refused: blue at 2 of 2 cpu_m ceiling"
        self.assertEqual(starve.classify_refusal("launch", reason), "ceiling")

    def test_launch_quota_is_quota(self):
        reason = "launch blue/worker refused: quota shut for role 'worker'"
        self.assertEqual(starve.classify_refusal("launch", reason), "quota")

    def test_launch_without_a_known_signal_is_no_eligible_work(self):
        self.assertEqual(starve.classify_refusal("launch", "not started: boom"), "no-eligible-work")

    def test_launch_role_cost_is_load(self):
        verdict = resources.admit(
            resources.Request(project="blue", role="worker"),
            resources.Charged(),
            resources.Limits(
                host=resources.Usage(cpu_m=1, memory_mb=10**9, pids=10**9),
                projects={"blue": resources.Share()},
            ),
            1000.0,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.code, resources.ROLE_COST)
        self.assertEqual(starve.classify_refusal("launch", verdict.reason), "load")

    def test_ticket_level_codes_are_not_capacity(self):
        for code in ("row", "blocked", "claim", "area", "hold", "review-missing", ""):
            with self.subTest(code=code):
                self.assertIsNone(starve.classify_refusal(code, "app#7: something"))

    def test_admission_templates_classify_through_the_real_gate(self):
        verdict = admission.admit(
            admission.Request(project="blue", repo="app", ticket=7),
            admission.State(live=[("blue", "app", 1)]),
            admission.Limits(total=1),
        )
        self.assertEqual(verdict.code, admission.TOTAL_FULL)
        self.assertEqual(starve.classify_refusal(verdict.code, verdict.reason), "load")

    def test_resources_templates_classify_through_the_real_gate(self):
        verdict = resources.admit(
            resources.Request(project="blue", role="worker"),
            resources.Charged(),
            resources.Limits(
                host=resources.Usage(cpu_m=10**9, memory_mb=10**9, pids=10**9),
                projects={"blue": resources.Share(cpu_ceiling_m=100)},
            ),
            1000.0,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.code, resources.PROJECT_CEILING)
        self.assertEqual(starve.classify_refusal("launch", verdict.reason), "ceiling")


def _exists_launcher(*args, **kwargs):
    from korapy import units

    raise units.UnitExists("unit drive-blue-app-7 is already live")


class SummarizeTest(unittest.TestCase):
    def test_started_rows_are_startable_without_a_cause(self):
        line = starve.summarize(
            [("start", "", "app#7: unclaimed, fresh start")],
            started=1,
            live=1,
            cap=4,
        )
        self.assertEqual(line["startable"], 1)
        self.assertEqual(line["causes"], {})

    def test_capacity_skips_are_startable_with_their_cause(self):
        line = starve.summarize(
            [
                ("skip", "cap", "app#7: day cap reached"),
                ("skip", "row", "app#8: merged, skipped"),
            ],
            started=0,
            live=0,
            cap=4,
        )
        self.assertEqual(line["startable"], 1)
        self.assertEqual(line["causes"], {"day-cap": 1})

    def test_load_factor_skips_are_startable_with_their_cause(self):
        reason = admission.load_refusal(2.5, 1.2, described="start blue app#7")
        line = starve.summarize(
            [("skip", admission.LOAD, reason)],
            started=0,
            live=0,
            cap=4,
        )
        self.assertEqual(line["startable"], 1)
        self.assertEqual(line["causes"], {"load": 1})
        self.assertTrue(starve.pressured(line))

    def test_a_spent_request_allowance_adds_its_cause(self):
        line = starve.summarize(
            [],
            started=0,
            live=0,
            cap=4,
            requests_spent=300,
            requests_cap=300,
            rest_exhausted=True,
        )
        self.assertEqual(line["causes"], {"requests": 1})

    def test_a_spent_allowance_without_decided_work_stays_quiet(self):
        line = starve.summarize(
            [("skip", "row", "app#8: merged, skipped")],
            started=0,
            live=0,
            cap=4,
            requests_spent=300,
            requests_cap=300,
            rest_exhausted=True,
        )
        self.assertEqual(line["startable"], 0)
        self.assertEqual(line["causes"], {"requests": 1})
        self.assertFalse(starve.pressured(line))
        lines = [dict(line, at=1000.0 + n) for n in range(3)]
        self.assertEqual(starve.verdict(lines, passes=3), ("idle-ok", None))

    def test_a_healthy_allowance_adds_no_cause(self):
        line = starve.summarize(
            [],
            started=0,
            live=0,
            cap=4,
            requests_spent=12,
            requests_cap=300,
            rest_exhausted=False,
        )
        self.assertEqual(line["causes"], {})

    def test_only_the_top_three_causes_are_kept(self):
        rows = [
            ("skip", "quota", "q"),
            ("skip", "quota", "q"),
            ("skip", "cap", "c"),
            ("skip", admission.TOTAL_FULL, "host full"),
            ("skip", admission.PROJECT_CEILING, "ceiling"),
        ]
        line = starve.summarize(rows, started=0, live=0, cap=4)
        self.assertEqual(len(line["causes"]), 3)
        self.assertEqual(line["causes"]["quota"], 2)


class PassLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-starve-log-")
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, "starve.jsonl")

    def test_a_missing_log_reads_empty(self):
        self.assertEqual(starve.read_pass_lines(self.log), [])

    def test_append_then_read_round_trips(self):
        line = starve.summarize([], started=0, live=0, cap=4)
        line["at"] = 1000.0
        starve.append_pass_line(self.log, line)
        lines = starve.read_pass_lines(self.log)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["at"], 1000.0)
        self.assertEqual(lines[0]["causes"], {})

    def test_the_log_stays_bounded(self):
        for n in range(starve.PASS_LOG_MAX + 10):
            line = dict(starve.summarize([], started=0, live=0, cap=4), at=float(n))
            starve.append_pass_line(self.log, line)
        lines = starve.read_pass_lines(self.log)
        self.assertEqual(len(lines), starve.PASS_LOG_MAX)
        self.assertEqual(lines[-1]["at"], float(starve.PASS_LOG_MAX + 9))

    def test_a_corrupt_line_fails_with_the_path_and_line(self):
        line = starve.summarize([], started=0, live=0, cap=4)
        line["at"] = 1.0
        with open(self.log, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")
            handle.write("not json\n")
        with self.assertRaises(starve.StarveError) as ctx:
            starve.read_pass_lines(self.log)
        self.assertIn(self.log, str(ctx.exception))
        self.assertIn("line 2", str(ctx.exception))

    def test_a_line_missing_its_numbers_fails(self):
        with open(self.log, "w", encoding="utf-8") as handle:
            handle.write('{"at": 1, "startable": "many"}\n')
        with self.assertRaises(starve.StarveError):
            starve.read_pass_lines(self.log)


class EpisodeTest(unittest.TestCase):
    def test_a_starved_verdict_sets_an_episode_and_notifies_once(self):
        sent = []
        state, notify = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNotNone(state)
        assert state is not None
        self.assertEqual(state["kind"], "starvation")
        self.assertEqual(state["cause"], "day-cap")
        self.assertEqual(state["since"], 3000.0)
        self.assertIsNotNone(notify)
        text, key = notify
        sent.append((text, key))
        self.assertIn("daily start cap", text)
        self.assertIn("fix", text.lower())
        self.assertEqual(key[0], "starvation")

    def test_no_second_notification_inside_the_window(self):
        state, first = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        _state2, second = starve.update_on_pass(
            state,
            verdict="starved",
            cause="day-cap",
            at=3000.0 + 100,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_renotify_after_the_window(self):
        state, _first = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        assert state is not None
        state2, second = starve.update_on_pass(
            state,
            verdict="starved",
            cause="day-cap",
            at=3000.0 + 7200,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNotNone(second)
        self.assertEqual(state2["notified_at"], 3000.0 + 7200)

    def test_recovery_clears_the_episode(self):
        state, _ = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        cleared, notify = starve.update_on_pass(
            state,
            verdict="idle-ok",
            cause=None,
            at=4000.0,
            startable=0,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNone(cleared)
        self.assertIsNone(notify)

    def test_recovery_is_quiet_without_an_episode(self):
        cleared, notify = starve.update_on_pass(
            None,
            verdict="idle-ok",
            cause=None,
            at=4000.0,
            startable=0,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNone(cleared)
        self.assertIsNone(notify)

    def test_a_changed_cause_starts_a_new_episode(self):
        state, _ = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        state2, notify = starve.update_on_pass(
            state,
            verdict="starved",
            cause="quota",
            at=3100.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        assert state2 is not None
        self.assertEqual(state2["since"], 3100.0)
        self.assertIsNotNone(notify)


class FailedPassTest(unittest.TestCase):
    def test_a_failed_pass_sets_a_failed_pass_episode_and_notifies(self):
        state, notify = starve.update_on_failure(None, at=3000.0, exit_code=3, renotify_s=7200)
        assert state is not None
        self.assertEqual(state["kind"], "failed-pass")
        self.assertIn("3", state["detail"])
        self.assertIsNotNone(notify)
        assert notify is not None
        self.assertIn("failed", notify[0])

    def test_repeated_failures_count_today(self):
        state, _ = starve.update_on_failure(None, at=3000.0, exit_code=3, renotify_s=7200)
        state2, second = starve.update_on_failure(state, at=3100.0, exit_code=4, renotify_s=7200)
        assert state2 is not None
        self.assertIn("2 times", state2["detail"])
        self.assertIsNone(second)

    def test_yesterday_failures_do_not_carry(self):
        state, _ = starve.update_on_failure(None, at=3000.0, exit_code=3, renotify_s=7200)
        state2, _ = starve.update_on_failure(state, at=3000.0 + 86400, exit_code=3, renotify_s=7200)
        assert state2 is not None
        self.assertIn("1 time", state2["detail"])

    def test_a_pass_line_clears_a_failed_pass_episode(self):
        state, _ = starve.update_on_failure(None, at=3000.0, exit_code=3, renotify_s=7200)
        cleared, notify = starve.update_on_pass(
            state,
            verdict="idle-ok",
            cause=None,
            at=4000.0,
            startable=0,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNone(cleared)
        self.assertIsNone(notify)

    def test_a_failure_without_a_prior_episode_carries_nothing(self):
        state, _ = starve.update_on_failure(None, at=3000.0, exit_code=3, renotify_s=7200)
        assert state is not None
        self.assertNotIn("starvation", state)

    def test_a_failure_carries_a_live_starvation_episode(self):
        starved, _ = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=1000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        failed, _ = starve.update_on_failure(starved, at=2000.0, exit_code=3, renotify_s=7200)
        assert failed is not None
        self.assertEqual(failed["kind"], "failed-pass")
        carried = failed.get("starvation")
        assert isinstance(carried, dict)
        self.assertEqual(carried["since"], 1000.0)
        self.assertEqual(carried["notified_at"], 1000.0)

    def test_repeated_failures_keep_the_carried_episode(self):
        starved, _ = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=1000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        failed, _ = starve.update_on_failure(starved, at=2000.0, exit_code=3, renotify_s=7200)
        failed2, _ = starve.update_on_failure(failed, at=2100.0, exit_code=4, renotify_s=7200)
        assert failed2 is not None
        carried = failed2.get("starvation")
        assert isinstance(carried, dict)
        self.assertEqual(carried["since"], 1000.0)

    def test_a_starved_pass_after_a_failure_resumes_without_renotifying(self):
        starved, first = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=1000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        self.assertIsNotNone(first)
        failed, _ = starve.update_on_failure(starved, at=2000.0, exit_code=3, renotify_s=7200)
        resumed, notify = starve.update_on_pass(
            failed,
            verdict="starved",
            cause="day-cap",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        assert resumed is not None
        self.assertEqual(resumed["kind"], "starvation")
        self.assertEqual(resumed["since"], 1000.0)
        self.assertIsNone(notify)

    def test_a_changed_cause_after_a_failure_starts_a_new_episode(self):
        starved, _ = starve.update_on_pass(
            None,
            verdict="starved",
            cause="day-cap",
            at=1000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        failed, _ = starve.update_on_failure(starved, at=2000.0, exit_code=3, renotify_s=7200)
        resumed, notify = starve.update_on_pass(
            failed,
            verdict="starved",
            cause="quota",
            at=3000.0,
            startable=2,
            live=0,
            cap=4,
            passes=3,
            renotify_s=7200,
        )
        assert resumed is not None
        self.assertEqual(resumed["since"], 3000.0)
        self.assertIsNotNone(notify)


class NotifyTextTest(unittest.TestCase):
    def test_the_notification_names_the_cause_and_the_fix(self):
        text, key = starve.render_notification(
            "starvation",
            cause="quota",
            detail="fleet starved: 3 passes, 2 waiting, 0 live of 4 slots (provider quota)",
            fix="wait for the quota reset",
        )
        self.assertIn("provider quota", text)
        self.assertIn("wait for the quota reset", text)
        self.assertEqual(key, ("starvation", "quota", "starving"))

    def test_a_failed_pass_notification_names_the_exit(self):
        text, _key = starve.render_notification(
            "failed-pass",
            cause="failed-pass",
            detail="drive pass failed 2 times today (last exit 3)",
            fix="run `korapy doctor`",
        )
        self.assertIn("failed 2 times", text)


class DoctorRowTest(unittest.TestCase):
    def test_no_view_carries_no_row(self):
        from korapy import doctor

        self.assertEqual(doctor.check_starvation(None), [])

    def test_no_episode_carries_no_row(self):
        from korapy import doctor

        self.assertEqual(doctor.check_starvation({"episode": None}), [])

    def test_an_episode_fails_naming_cause_and_fix(self):
        from korapy import doctor

        episode = {
            "kind": "starvation",
            "cause": "day-cap",
            "detail": "fleet starved: 3 passes, 2 waiting, 0 live of 4 slots (daily start cap)",
            "fix": "wait for the UTC-day rollover",
        }
        (row,) = doctor.check_starvation({"episode": episode})
        self.assertEqual(row.name, "starvation")
        self.assertEqual(row.status, "fail")
        self.assertIn("daily start cap", row.detail)
        self.assertIn("UTC-day rollover", row.fix)

    def test_an_unreadable_input_fails_with_the_exact_message(self):
        from korapy import doctor

        message = "starvation pass log /x/starve.jsonl is unreadable"
        (row,) = doctor.check_starvation({"error": message})
        self.assertEqual(row.name, "starvation")
        self.assertEqual(row.status, "fail")
        self.assertEqual(row.detail, message)


class LoadStarvationViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-starve-view-")
        self.addCleanup(self.tmp.cleanup)
        self.log = os.path.join(self.tmp.name, "starve.jsonl")
        self.state = os.path.join(self.tmp.name, "starve-state.json")

    def test_missing_files_carry_no_row(self):
        from korapy import doctor

        self.assertIsNone(doctor.load_starvation_view(log_path=self.log, state_path=self.state))

    def test_an_active_episode_reads_through(self):
        from korapy import doctor

        episode = {"kind": "starvation", "cause": "quota", "detail": "d", "fix": "f"}
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(episode))
        view = doctor.load_starvation_view(log_path=self.log, state_path=self.state)
        assert view is not None
        self.assertEqual(view["episode"], episode)

    def test_an_unreadable_log_fails_closed_with_the_exact_message(self):
        from korapy import doctor

        # A directory at the path: opening it raises on every platform,
        # without depending on file permissions.
        os.mkdir(self.log)
        view = doctor.load_starvation_view(log_path=self.log, state_path=self.state)
        assert view is not None
        self.assertEqual(view["error"], f"starvation pass log {self.log} is unreadable")

    def test_a_corrupt_state_fails_closed_with_the_exact_message(self):
        from korapy import doctor

        with open(self.log, "w", encoding="utf-8") as handle:
            handle.write("")
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write("not json")
        view = doctor.load_starvation_view(log_path=self.log, state_path=self.state)
        assert view is not None
        self.assertEqual(view["error"], f"starvation notify state {self.state} is corrupt")

    def test_a_cleared_state_clears_the_row(self):
        from korapy import doctor

        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write("")
        self.assertIsNone(doctor.load_starvation_view(log_path=self.log, state_path=self.state))

    def test_a_cleared_state_beside_a_pass_log_reads_quiet(self):
        from korapy import doctor

        line = starve.summarize([], started=0, live=0, cap=4)
        line["at"] = 1000.0
        starve.append_pass_line(self.log, line)
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write("")
        view = doctor.load_starvation_view(log_path=self.log, state_path=self.state)
        assert view is not None
        self.assertIsNone(view["episode"])


class NeedsYouTest(unittest.TestCase):
    def test_a_starvation_fail_row_reaches_the_needs_you_list(self):
        from korapy import doctor, needsyou

        (row,) = doctor.check_starvation(
            {
                "episode": {
                    "kind": "starvation",
                    "cause": "quota",
                    "detail": "fleet starved: 3 passes, 2 waiting (provider quota)",
                    "fix": "wait for the quota reset",
                }
            }
        )
        failing = needsyou.doctor_failing([row])
        self.assertNotEqual(failing, "unknown")
        assert isinstance(failing, list)
        self.assertEqual(failing[0]["name"], "starvation")
        self.assertIn("provider quota", failing[0]["detail"])
        items = needsyou._doctor_items(failing)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "doctor")
        self.assertEqual(items[0]["do"], "wait for the quota reset")


class WhyFleetTest(unittest.TestCase):
    def test_no_fleet_reading_carries_no_fleet_line(self):
        from korapy import why

        doc = why.explain("app", 7, now=1000.0)
        self.assertNotIn("fleet:", why.render_text(doc))

    def test_a_quiet_fleet_carries_no_fleet_line(self):
        from korapy import why

        doc = why.explain("app", 7, fleet={"episode": None}, now=1000.0)
        self.assertNotIn("fleet:", why.render_text(doc))

    def test_an_active_episode_names_the_cause_and_fix(self):
        from korapy import why

        doc = why.explain(
            "app",
            7,
            fleet={
                "episode": {
                    "kind": "starvation",
                    "cause": "pause",
                    "detail": "fleet starved (pause file): 2 waiting",
                    "fix": "remove the pause file",
                }
            },
            now=1000.0,
        )
        text = why.render_text(doc)
        self.assertIn("fleet: fleet starved (pause file): 2 waiting", text)
        self.assertIn("fix: remove the pause file", text)

    def test_a_broken_check_reads_unavailable(self):
        from korapy import why

        doc = why.explain("app", 7, fleet={"error": "starvation pass log gone"}, now=1000.0)
        self.assertIn("fleet: starvation pass log gone", why.render_text(doc))

    def test_cmd_why_joins_the_starvation_seam(self):
        import argparse
        import io
        from contextlib import redirect_stdout

        from korapy import why

        seen = []
        args = argparse.Namespace(repo="app", number=7, last=5, json=False)
        seams = why.Seams(
            setup=lambda: why.Setup(store=None, registered=[], pairs=[]),
            plan_row=lambda *a: None,
            claim=lambda *a: None,
            agents=lambda *a: [],
            session=lambda *a: None,
            review=lambda *a: None,
            merge=lambda *a: None,
            journal=lambda *a: [],
            now=lambda: 1000.0,
            starvation=lambda: seen.append(True) or {"episode": None},
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = why.cmd_why(args, seams=seams)
        self.assertEqual(code, 1)
        self.assertEqual(seen, [True])
        self.assertNotIn("fleet:", out.getvalue())


class DriveHookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-starve-pass-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.day = os.path.join(self.tmp.name, "starts.json")
        self.log = os.path.join(self.tmp.name, "starve.jsonl")
        self.state = os.path.join(self.tmp.name, "starve-state.json")
        self.sent = []

    def send(self, text, *, key):
        self.sent.append((text, key))

    def run_capped(self, **fields):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, title="Title 7", updated_at=1900.0)])
        out, err = io.StringIO(), io.StringIO()
        fields.setdefault("day_path", self.day)
        fields.setdefault("max_starts", 1)
        fields.setdefault("starve_log", self.log)
        fields.setdefault("starve_state", self.state)
        fields.setdefault("starve_send", self.send)
        fields.setdefault("starve_passes", 3)
        fields.setdefault("starve_renotify_s", 7200)
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=None,
            **fields,
        )
        return code, out.getvalue(), err.getvalue()

    def test_a_capped_pass_records_a_pressuring_line(self):
        drivestate.write_day_count(self.day, drivestate._day_string(2000.0), 1)
        code, _out, _err = self.run_capped()
        self.assertEqual(code, 1)
        lines = starve.read_pass_lines(self.log)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["startable"], 1)
        self.assertEqual(lines[0]["causes"], {"day-cap": 1})
        self.assertEqual(lines[0]["live"], 0)
        self.assertEqual(lines[0]["cap"], 4)

    def test_three_capped_passes_raise_one_notification(self):
        drivestate.write_day_count(self.day, drivestate._day_string(2000.0), 1)
        for _ in range(3):
            if os.path.exists(self.db):
                os.remove(self.db)
            code, _out, _err = self.run_capped()
            self.assertEqual(code, 1)
        self.assertEqual(len(starve.read_pass_lines(self.log)), 3)
        episode = starve.load_state(self.state)
        assert episode is not None
        self.assertEqual(episode["cause"], "day-cap")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("daily start cap", self.sent[0][0])

    def test_a_plan_pass_writes_nothing(self):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, title="Title 7", updated_at=1900.0)])
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=None,
            starve_log=self.log,
            starve_state=self.state,
            starve_send=self.send,
        )
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.log))
        self.assertFalse(os.path.exists(self.state))

    def test_a_paused_plan_pass_writes_nothing(self):
        from tests.test_drive import stored
        from tests.test_drive_claims import drive_pass
        from tests.test_tracker import FakeTracker, reading

        pause = os.path.join(self.tmp.name, "drive.pause")
        with open(pause, "w", encoding="utf-8") as handle:
            handle.write("operator hold\n")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading(repo="app", number=7, title="Title 7", updated_at=1900.0)])
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            pause_path=pause,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            fake_tracker=fake,
            launcher=None,
            starve_log=self.log,
            starve_state=self.state,
            starve_send=self.send,
        )
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.log))
        self.assertFalse(os.path.exists(self.state))
        self.assertEqual(self.sent, [])

    def test_a_paused_pass_carries_the_last_numbers(self):
        pause = os.path.join(self.tmp.name, "drive.pause")
        with open(pause, "w", encoding="utf-8") as handle:
            handle.write("operator hold\n")
        seed = starve.summarize(
            [("skip", "cap", "app#7: day cap reached")], started=0, live=0, cap=4
        )
        seed["at"] = 1000.0
        starve.append_pass_line(self.log, seed)
        starve.append_pass_line(self.log, dict(seed, at=1500.0))
        code, _out, _err = self.run_capped(pause_path=pause, freeze_path=None)
        self.assertEqual(code, 1)
        lines = starve.read_pass_lines(self.log)
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[-1]["paused"], "operator hold")
        self.assertEqual(lines[-1]["startable"], 1)
        episode = starve.load_state(self.state)
        assert episode is not None
        self.assertEqual(episode["kind"], "starvation")
        self.assertEqual(len(self.sent), 1)

    def test_a_broken_log_warns_and_keeps_the_pass_exit(self):
        with open(self.log, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
        drivestate.write_day_count(self.day, drivestate._day_string(2000.0), 1)
        code, _out, err = self.run_capped()
        self.assertEqual(code, 1)
        self.assertIn("cannot record starvation", err)


def write_journal(path, entries):
    with open(path, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")


class NoteFailureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-note-failure-")
        self.addCleanup(self.tmp.cleanup)
        self.journal = os.path.join(self.tmp.name, "journal.jsonl")
        self.state = os.path.join(self.tmp.name, "starve-state.json")
        self.sent = []

    def send(self, text, *, key):
        self.sent.append((text, key))

    def note(self, **fields):
        fields.setdefault("journal_path", self.journal)
        fields.setdefault("state_path", self.state)
        fields.setdefault("send", self.send)
        fields.setdefault("renotify_s", 7200)
        return drive.cmd_note_failure(None, **fields)

    def test_a_clean_pass_end_is_quiet(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 0},
            ],
        )
        self.assertEqual(self.note(now=1200.0), 1)
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(self.state))

    def test_a_nothing_to_do_pass_end_is_quiet(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 1},
            ],
        )
        self.assertEqual(self.note(now=1200.0), 1)
        self.assertEqual(self.sent, [])

    def test_a_failed_pass_end_records_and_notifies(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3, "started": 0},
            ],
        )
        self.assertEqual(self.note(now=1200.0), 0)
        episode = starve.load_state(self.state)
        assert episode is not None
        self.assertEqual(episode["kind"], "failed-pass")
        self.assertIn("last exit 3", episode["detail"])
        self.assertEqual(len(self.sent), 1)

    def test_reexamining_one_pass_end_notifies_nothing_new(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3, "started": 0},
            ],
        )
        self.assertEqual(self.note(now=1200.0), 0)
        self.assertEqual(self.note(now=1300.0), 0)
        self.assertEqual(len(self.sent), 1)

    def test_a_later_clean_pass_end_clears_the_episode(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3, "started": 0},
            ],
        )
        self.assertEqual(self.note(now=1200.0), 0)
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 2000.0},
                {"event": "pass_end", "at": 2100.0, "exit": 0, "started": 1},
            ],
        )
        self.assertEqual(self.note(now=2200.0), 1)
        self.assertIsNone(starve.load_state(self.state))

    def test_a_fresh_start_after_a_stale_failure_end_stays_quiet(self):
        # Pass A failed (exit 3); pass C started after it and still
        # holds the lock when pass B loses the race (exit 2 writes no
        # pass_end) and the hook fires. The loop proved itself alive,
        # so the hook records nothing instead of re-announcing A.
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3},
                {"event": "pass_start", "at": 1200.0},
            ],
        )
        self.assertEqual(self.note(now=1300.0), 1)
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(self.state))

    def test_a_fresh_start_keeps_a_prior_failure_episode(self):
        # Same race, but A's episode is still on disk: the quiet hook
        # neither re-notifies nor clears what a running pass has not
        # yet superseded.
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3},
            ],
        )
        self.assertEqual(self.note(now=1150.0), 0)
        before = starve.load_state(self.state)
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3},
                {"event": "pass_start", "at": 1200.0},
            ],
        )
        self.assertEqual(self.note(now=1300.0), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(starve.load_state(self.state), before)

    def test_a_stale_start_after_a_failure_end_still_records(self):
        # A dangling start older than the start timeout is not a live
        # holder: the hook still records the stale failure end instead
        # of staying quiet or reading it as a death.
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3},
                {"event": "pass_start", "at": 1200.0},
            ],
        )
        now = 1200.0 + drive.SERVICE_TIMEOUT_START_SEC + 1
        self.assertEqual(self.note(now=now), 0)
        episode = starve.load_state(self.state)
        assert episode is not None
        self.assertEqual(episode["kind"], "failed-pass")
        self.assertIn("last exit 3", episode["detail"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.note(now=now + 60.0), 0)
        self.assertEqual(len(self.sent), 1)

    def test_a_stale_dangling_start_reads_as_a_death(self):
        write_journal(self.journal, [{"event": "pass_start", "at": 1000.0}])
        self.assertEqual(self.note(now=1000.0 + drive.SERVICE_TIMEOUT_START_SEC + 1), 0)
        episode = starve.load_state(self.state)
        assert episode is not None
        self.assertIn("no pass end", episode["detail"])
        self.assertEqual(len(self.sent), 1)

    def test_a_fresh_dangling_start_stays_quiet(self):
        write_journal(self.journal, [{"event": "pass_start", "at": 1000.0}])
        self.assertEqual(self.note(now=1100.0), 1)
        self.assertEqual(self.sent, [])

    def test_a_missing_journal_is_a_usage_error(self):
        self.assertEqual(self.note(now=1200.0), 4)

    def test_a_broken_state_is_a_usage_error(self):
        write_journal(
            self.journal,
            [
                {"event": "pass_start", "at": 1000.0},
                {"event": "pass_end", "at": 1100.0, "exit": 3, "started": 0},
            ],
        )
        with open(self.state, "w", encoding="utf-8") as handle:
            handle.write("not json")
        self.assertEqual(self.note(now=1200.0), 4)


class FailureUnitTest(unittest.TestCase):
    def test_the_service_names_the_failure_hook(self):
        self.assertIn(f"OnFailure={drive.FAIL_SERVICE_NAME}", drive.service_text())

    def test_the_failure_unit_reports_through_note_failure(self):
        text = drive.fail_service_text()
        self.assertIn("Type=oneshot", text)
        self.assertIn("drive note-failure", text)
        self.assertNotIn("[Install]", text)

    def test_the_failure_unit_names_an_explicit_binary_when_given(self):
        text = drive.fail_service_text("/opt/fleet/bin/korapy")
        self.assertIn("ExecStart=/opt/fleet/bin/korapy drive note-failure", text)

    def test_the_failure_unit_keeps_the_unit_binary_dir_on_path(self):
        text = drive.fail_service_text()
        self.assertIn(
            "Environment=PATH=%h/.local/bin:"
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n",
            text,
        )

    def test_the_failure_unit_path_follows_an_explicit_binary(self):
        text = drive.fail_service_text("/opt/fleet/bin/korapy")
        self.assertIn("Environment=PATH=/opt/fleet/bin:", text)
        self.assertNotIn("%h", text)

    def test_the_parser_knows_note_failure(self):
        from korapy import cli

        args = cli.build_parser().parse_args(["drive", "note-failure"])
        self.assertEqual(args.drive_verb, "note-failure")
        self.assertFalse(args.plan)

    def test_install_writes_the_failure_unit_beside_the_timer_units(self):
        import subprocess

        tmp = tempfile.mkdtemp(prefix="korapy-fail-home-")
        env = {"XDG_CONFIG_HOME": os.path.join(tmp, "config")}
        text = drive.fail_service_text()
        service_path, timer_path, _ = drive.install_timer(
            env=env,
            run=lambda argv, timeout: subprocess.CompletedProcess(argv, 0, "", ""),
        )
        with open(drive.fail_unit_path(env), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), text)
        self.assertEqual((service_path, timer_path), drive.unit_paths(env))


class SettingsTest(unittest.TestCase):
    def test_the_day_string_is_the_canonical_resolver(self):
        self.assertIs(starve._day_string, drivestate._day_string)

    def test_starvation_settings_are_registered_with_the_ticket_defaults(self):
        from korapy import settings

        self.assertIn("korapy.starve", settings.PROVIDERS)
        self.assertEqual(settings.REGISTRY["starvation.passes"].default, 3)
        self.assertEqual(settings.REGISTRY["starvation.renotify"].default, 7200)

    def test_a_zero_pass_threshold_is_rejected(self):
        from korapy import settings

        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={"starvation.passes": 0}, project={}, env={})

    def test_a_zero_renotify_window_is_rejected(self):
        from korapy import settings

        with self.assertRaises(settings.SettingsError):
            settings.resolve(host={"starvation.renotify": 0}, project={}, env={})
