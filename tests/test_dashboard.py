"""Ticket 651: data panels behind new snapshot fields.

Pure-builder tests for `korapy.dashboard`: one reader per fact, and
every panel's missing-source shape. No state dirs, no network.
"""

import unittest

from korapy import dashboard

T0 = 1_800_000_000.0


def entry(note="", last_seen=None, outcome=None, ended_at=None, role=None):
    return {
        "id": "a1",
        "role": role,
        "note": note,
        "last_seen": T0 - 10 if last_seen is None else last_seen,
        "started_at": T0 - 100,
        "ended_at": ended_at,
        "outcome": outcome,
    }


class AgentState(unittest.TestCase):
    def test_finished_failed_outcomes(self):
        ok = dashboard.agent_state(entry(ended_at=T0 - 5, outcome="ok"), "finished", T0)
        failed = dashboard.agent_state(entry(ended_at=T0 - 5, outcome="failed"), "finished", T0)
        self.assertEqual(ok["derived"], "finished")
        self.assertEqual(failed["derived"], "failed")

    def test_finished_timed_out_outcome(self):
        got = dashboard.agent_state(entry(ended_at=T0 - 5, outcome="timed-out"), "finished", T0)
        self.assertEqual(got["derived"], "timed-out")

    def test_stale_reads_stalled(self):
        self.assertEqual(dashboard.agent_state(entry(), "stale", T0)["derived"], "stalled")

    def test_note_signals_win_in_order(self):
        self.assertEqual(
            dashboard.agent_state(entry(note="blocked on review"), "live", T0)["derived"],
            "blocked",
        )
        self.assertEqual(
            dashboard.agent_state(entry(note="quick question?"), "live", T0)["derived"],
            "asking",
        )
        self.assertEqual(
            dashboard.agent_state(entry(note="running tests"), "live", T0)["derived"],
            "testing",
        )
        self.assertEqual(
            dashboard.agent_state(entry(note="building wheels"), "live", T0)["derived"],
            "building",
        )
        self.assertEqual(
            dashboard.agent_state(entry(note="needs review"), "live", T0)["derived"],
            "review",
        )
        self.assertEqual(
            dashboard.agent_state(entry(note="doing things"), "live", T0)["derived"],
            "working",
        )

    def test_substrings_are_not_signals(self):
        for note in (
            "task sync running",
            "latest deploy",
            "rebuild image",
            "contest results",
        ):
            got = dashboard.agent_state(entry(note=note), "live", T0)
            self.assertEqual(got["derived"], "working", note)

    def test_idle_when_note_empty_and_old(self):
        got = dashboard.agent_state(entry(note="", last_seen=T0 - 400), "live", T0)
        self.assertEqual(got["derived"], "idle")

    def test_idle_s_and_doing(self):
        got = dashboard.agent_state(entry(note="  hello world  ", last_seen=T0 - 42), "live", T0)
        self.assertEqual(got["idle_s"], 42)
        self.assertEqual(got["doing"], "hello world")

    def test_missing_note_reads_unknown(self):
        got = dashboard.agent_state(entry(note=None), "live", T0)
        self.assertEqual(got["doing"], "unknown")

    def test_busy_command_reads_humanized_working_with_command_and_age(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "make check", "age_s": 840},
        )
        self.assertEqual(got["derived"], "working")
        self.assertEqual(got["doing"], "running make check, 14 min")

    def test_busy_command_keeps_the_note_signal(self):
        got = dashboard.agent_state(
            entry(note="running tests", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "make check", "age_s": 840},
        )
        self.assertEqual(got["derived"], "testing")
        self.assertEqual(got["doing"], "running tests")

    def test_busy_command_is_ignored_off_live_rows(self):
        command = {"name": "make check", "age_s": 840}
        stale = dashboard.agent_state(entry(), "stale", T0, command=command)
        self.assertEqual(stale["derived"], "stalled")
        finished = dashboard.agent_state(
            entry(ended_at=T0 - 5, outcome="ok"), "finished", T0, command=command
        )
        self.assertEqual(finished["derived"], "finished")

    def test_broken_command_reads_as_no_command(self):
        for bad in (None, {}, {"name": "", "age_s": 1}, {"name": "x", "age_s": "soon"}):
            got = dashboard.agent_state(entry(note="", last_seen=T0 - 900), "live", T0, command=bad)
            self.assertEqual(got["derived"], "idle", repr(bad))
            self.assertEqual(got["doing"], "unknown", repr(bad))

    def test_unreadable_time_reads_unknown(self):
        got = dashboard.agent_state(entry(last_seen="soon"), "live", T0)
        self.assertEqual(got["idle_s"], "unknown")

    def test_agent_status_words_are_the_five_server_words(self):
        words = set()
        for state in ("live", "stale", "finished"):
            for derived in ("working", "failed", "timed-out", "finished"):
                for idle in (0, 10_000, "unknown"):
                    for command in (None, "make check"):
                        words.add(
                            dashboard.agent_status(
                                {
                                    "state": state,
                                    "derived": derived,
                                    "idle_s": idle,
                                    "command": command,
                                },
                                600,
                            )
                        )
        self.assertEqual(words, {"running", "quiet", "lost", "failed", "ended"})

    def test_agent_status_finished_failed_and_timed_out(self):
        for derived in ("failed", "timed-out"):
            self.assertEqual(
                dashboard.agent_status({"state": "finished", "derived": derived}, 600),
                "failed",
                derived,
            )

    def test_agent_status_finished_other_outcomes_end(self):
        for derived in ("finished", "working", None, "unknown"):
            self.assertEqual(
                dashboard.agent_status({"state": "finished", "derived": derived}, 600),
                "ended",
                repr(derived),
            )

    def test_agent_status_finished_ignores_command(self):
        for derived, word in (("failed", "failed"), ("timed-out", "failed"), ("finished", "ended")):
            self.assertEqual(
                dashboard.agent_status(
                    {
                        "state": "finished",
                        "derived": derived,
                        "idle_s": 10_000,
                        "command": "make check",
                    },
                    600,
                ),
                word,
                derived,
            )

    def test_agent_status_stale_is_lost(self):
        self.assertEqual(
            dashboard.agent_status(
                {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": "make check"},
                600,
            ),
            "lost",
        )

    def test_agent_status_stale_with_a_live_unit_is_quiet(self):
        """Ticket 1977: a running unit with no fresh heartbeat reads quiet, not lost."""
        self.assertEqual(
            dashboard.agent_status(
                {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None},
                600,
                True,
            ),
            "quiet",
        )

    def test_agent_status_stale_with_live_unit_and_fresh_transcript_runs(self):
        """Ticket 2309: a stale heartbeat with a live unit and fresh output runs."""
        self.assertEqual(
            dashboard.agent_status(
                {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None},
                600,
                True,
                transcript_age_s=10,
            ),
            "running",
        )

    def test_agent_status_stale_with_live_unit_and_old_transcript_stays_quiet(self):
        """Ticket 2309: a stale heartbeat with a live unit and old output stays quiet."""
        self.assertEqual(
            dashboard.agent_status(
                {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None},
                600,
                True,
                transcript_age_s=900,
            ),
            "quiet",
        )

    def test_agent_status_stale_without_live_unit_stays_lost_with_fresh_transcript(self):
        """Ticket 2309: no live unit still reads lost, even with fresh output."""
        for unit_live in (None, False):
            self.assertEqual(
                dashboard.agent_status(
                    {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None},
                    600,
                    unit_live,
                    transcript_age_s=10,
                ),
                "lost",
                repr(unit_live),
            )

    def test_agent_status_finished_ignores_fresh_transcript(self):
        self.assertEqual(
            dashboard.agent_status(
                {"state": "finished", "derived": "finished", "idle_s": 10_000, "command": None},
                600,
                True,
                transcript_age_s=10,
            ),
            "ended",
        )

    def test_agent_status_live_with_fresh_transcript_runs_past_the_quiet_bound(self):
        self.assertEqual(
            dashboard.agent_status(
                {"state": "live", "derived": "working", "idle_s": 900, "command": None},
                600,
                None,
                transcript_age_s=10,
            ),
            "running",
        )

    def test_agent_status_stale_with_a_dead_unit_is_lost(self):
        self.assertEqual(
            dashboard.agent_status(
                {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None},
                600,
                False,
            ),
            "lost",
        )

    def test_agent_status_stale_with_unknown_liveness_stays_lost(self):
        for unknown in (None, 0, "yes"):
            self.assertEqual(
                dashboard.agent_status(
                    {
                        "state": "stale",
                        "derived": "stalled",
                        "idle_s": 10_000,
                        "command": None,
                    },
                    600,
                    unknown,
                ),
                "lost",
                repr(unknown),
            )

    def test_agent_status_live_command_runs_past_the_quiet_bound(self):
        self.assertEqual(
            dashboard.agent_status(
                {"state": "live", "derived": "working", "idle_s": 10_000, "command": "make check"},
                600,
            ),
            "running",
        )

    def test_agent_status_live_empty_command_falls_back_to_idle(self):
        for command in (None, ""):
            quiet = dashboard.agent_status(
                {"state": "live", "derived": "working", "idle_s": 900, "command": command},
                600,
            )
            self.assertEqual(quiet, "quiet", repr(command))
            running = dashboard.agent_status(
                {"state": "live", "derived": "working", "idle_s": 10, "command": command},
                600,
            )
            self.assertEqual(running, "running", repr(command))

    def test_agent_status_quiet_bound_is_inclusive(self):
        row = {"state": "live", "derived": "working", "idle_s": 600, "command": None}
        self.assertEqual(dashboard.agent_status(row, 600), "quiet")
        row = {"state": "live", "derived": "working", "idle_s": 599, "command": None}
        self.assertEqual(dashboard.agent_status(row, 600), "running")

    def test_agent_status_unreadable_idle_runs(self):
        for idle in ("unknown", None, True):
            self.assertEqual(
                dashboard.agent_status(
                    {"state": "live", "derived": "working", "idle_s": idle, "command": None},
                    600,
                ),
                "running",
                repr(idle),
            )

    def test_agent_status_non_rows_read_unknown(self):
        for row in (None, [], "agent-a1"):
            self.assertEqual(dashboard.agent_status(row, 600), "unknown", repr(row))

    def test_agent_status_unexpected_state_falls_back_to_idle(self):
        quiet = dashboard.agent_status(
            {"state": "gone", "derived": "working", "idle_s": 900, "command": None}, 600
        )
        self.assertEqual(quiet, "quiet")
        running = dashboard.agent_status(
            {"state": "gone", "derived": "working", "idle_s": 1, "command": None}, 600
        )
        self.assertEqual(running, "running")

    def test_agent_status_unusable_bound_runs(self):
        row = {"state": "live", "derived": "working", "idle_s": 10_000, "command": None}
        for bound in (None, "soon", float("nan")):
            self.assertEqual(dashboard.agent_status(row, bound), "running", repr(bound))

    def test_agent_status_unusable_bound_keeps_stale_quiet(self):
        """Ticket 2313: a stale row with a live unit stays quiet without a usable bound."""
        stale = {"state": "stale", "derived": "stalled", "idle_s": 10_000, "command": None}
        for bound in (None, "soon", float("nan")):
            for age in (None, 10):
                self.assertEqual(
                    dashboard.agent_status(stale, bound, True, transcript_age_s=age),
                    "quiet",
                    repr((bound, age)),
                )

    def test_urgency_orders_blocked_before_finished(self):
        rows = [
            {"derived": "finished", "project": "", "repo": "", "number": None, "id": "b"},
            {"derived": "blocked", "project": "", "repo": "", "number": None, "id": "a"},
        ]
        self.assertEqual([row["id"] for row in sorted(rows, key=dashboard.sort_key)], ["a", "b"])


class HonestQuota(unittest.TestCase):
    def test_measured_source_when_windows(self):
        got = dashboard.quota_honesty(
            {"state": "ok", "windows": {"w": {"used_pct": 10.0}}, "error": None}
        )
        self.assertEqual(got["source"], "measured")
        self.assertFalse(got["read_failed"])

    def test_stale_windows_read_estimate(self):
        got = dashboard.quota_honesty(
            {
                "state": "ok",
                "stale": True,
                "windows": {"w": {"used_pct": 10.0}},
                "read_at": T0 - 10,
                "error": None,
            }
        )
        self.assertEqual(got["source"], "estimate")

    def test_windows_carry_the_provider_source(self):
        view = dashboard.with_honest_quota(
            {
                "now": T0,
                "providers": {
                    "p": {
                        "state": "ok",
                        "stale": False,
                        "windows": {"w": {"used_pct": 10.0, "resets_at": None}},
                        "read_at": T0,
                        "error": None,
                    }
                },
            }
        )
        self.assertEqual(view["providers"]["p"]["windows"]["w"]["source"], "measured")

    def test_two_providers_keep_their_own_source(self):
        view = dashboard.with_honest_quota(
            {
                "now": T0,
                "providers": {
                    "fresh": {
                        "state": "ok",
                        "stale": False,
                        "windows": {"w": {"used_pct": 10.0, "resets_at": None}},
                        "read_at": T0,
                        "error": None,
                    },
                    "old": {
                        "state": "ok",
                        "stale": True,
                        "windows": {"w": {"used_pct": 10.0, "resets_at": None}},
                        "read_at": T0 - 9999,
                        "error": None,
                    },
                },
            }
        )
        self.assertEqual(view["providers"]["fresh"]["source"], "measured")
        self.assertEqual(view["providers"]["old"]["source"], "estimate")

    def test_estimate_when_no_windows(self):
        got = dashboard.quota_honesty(
            {"state": "unknown", "windows": None, "error": None, "read_at": T0 - 10}
        )
        self.assertEqual(got["source"], "estimate")

    def test_bare_ok_state_reads_unknown(self):
        got = dashboard.quota_honesty({"state": "ok"})
        self.assertEqual(got["source"], "unknown")
        self.assertEqual(got["error_trimmed"], "unknown")

    def test_ok_with_a_reading_reads_measured(self):
        got = dashboard.quota_honesty(
            {"state": "ok", "windows": None, "error": None, "read_at": T0 - 10}
        )
        self.assertEqual(got["source"], "measured")

    def test_unknown_when_no_provider(self):
        got = dashboard.quota_honesty(None)
        self.assertEqual(got["source"], "unknown")
        self.assertEqual(got["error_trimmed"], "unknown")

    def test_error_trimmed_and_flagged(self):
        got = dashboard.quota_honesty({"state": "unknown", "windows": None, "error": "x" * 500})
        self.assertTrue(got["read_failed"])
        self.assertEqual(len(got["error_trimmed"]), dashboard.ERROR_TRIM)


class Attention(unittest.TestCase):
    def test_partitions_questions_and_merges(self):
        events = [
            {"kind": "question", "ref": "r#1", "question": "q?"},
            {"kind": "held-merge", "ref": "r#2", "reason": "checks"},
            {"kind": "coordinator-review", "ref": "r#3"},
        ]
        got = dashboard.attention(events)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(len(got["needs_decision"]), 1)
        self.assertEqual(len(got["ready_to_merge"]), 1)
        self.assertEqual(got["coordinator_handled"], 1)

    def test_two_questions_both_list_in_order(self):
        events = [
            {"kind": "question", "ref": "r#1", "question": "first?"},
            {"kind": "question", "ref": "r#2", "question": "second?"},
        ]
        got = dashboard.attention(events)
        self.assertEqual([item["ref"] for item in got["needs_decision"]], ["r#1", "r#2"])
        self.assertEqual(len(got["items"]), 2)

    def test_missing_source_reads_unknown(self):
        got = dashboard.attention(None)
        self.assertEqual(got["state"], "unknown")
        self.assertEqual(got["needs_decision"], "unknown")

    def test_broken_source_reads_error(self):
        got = dashboard.attention(ValueError("boom"))
        self.assertEqual(got["state"], "error")

    def test_wrong_shaped_source_reads_error_not_ready(self):
        for bad in ("oops", {"needs_decision": []}, 42, ["oops"]):
            got = dashboard.attention(bad)
            self.assertEqual(got["state"], "error", repr(bad))

    def test_gave_up_ships_list_with_tests_and_log(self):
        rows = [
            {
                "ref": "fix/2330-ship",
                "ticket": 2330,
                "branch": "fix/2330-ship",
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "age_s": 400.0,
                "count": 2,
                "retry_due": False,
            }
        ]
        got = dashboard.attention([], ship_gave_up=rows)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["ship_gave_up"], rows)
        self.assertEqual(got["items"], [])

    def test_unreadable_give_ups_read_unknown(self):
        for bad in (ValueError("torn"), "oops", ["oops"], {"rows": []}):
            got = dashboard.attention([], ship_gave_up=bad)
            self.assertEqual(got["ship_gave_up"], "unknown", repr(bad))
        got = dashboard.attention(None)
        self.assertEqual(got["ship_gave_up"], "unknown")


class DoctorRow(unittest.TestCase):
    """Ticket 669: failing doctor rows inside the attention band."""

    CHECKS = [
        {"name": "deps:git", "status": "fail", "detail": "git missing", "fix": "install git"},
        {"name": "accounts", "status": "ok", "detail": "usable", "fix": ""},
        {"name": "linger", "status": "warn", "detail": "linger off", "fix": "enable linger"},
    ]

    def test_failing_rows_carry_name_detail_and_fix(self):
        got = dashboard.attention([], self.CHECKS)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            got["doctor_failing"],
            [{"name": "deps:git", "detail": "git missing", "fix": "install git"}],
        )

    def test_no_doctor_reading_reads_unknown(self):
        self.assertEqual(dashboard.attention([])["doctor_failing"], "unknown")
        self.assertEqual(dashboard.attention([], None)["doctor_failing"], "unknown")

    def test_broken_doctor_reading_reads_unknown_not_error(self):
        got = dashboard.attention([], ValueError("cache corrupt"))
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["doctor_failing"], "unknown")

    def test_wrong_shaped_doctor_reading_reads_unknown(self):
        for bad in ("oops", 42, {"checks": []}):
            self.assertEqual(dashboard.attention([], bad)["doctor_failing"], "unknown", repr(bad))

    def test_two_failing_rows_both_list_in_order(self):
        checks = [
            {"name": "deps:a", "status": "fail", "detail": "a gone", "fix": "install a"},
            {"name": "deps:b", "status": "fail", "detail": "b gone", "fix": "install b"},
        ]
        got = dashboard.attention([], checks)
        self.assertEqual([row["name"] for row in got["doctor_failing"]], ["deps:a", "deps:b"])

    def test_warn_and_ok_rows_are_not_failing(self):
        got = dashboard.attention([], self.CHECKS[1:])
        self.assertEqual(got["doctor_failing"], [])

    def test_check_objects_and_missing_fields_read_unknown_parts(self):
        from korapy import doctor

        got = dashboard.attention([], [doctor.Check("deps:x", "fail", "", "")])
        self.assertEqual(
            got["doctor_failing"], [{"name": "deps:x", "detail": "unknown", "fix": "unknown"}]
        )

    def test_doctor_rows_survive_a_missing_event_queue(self):
        got = dashboard.attention(None, self.CHECKS)
        self.assertEqual(got["state"], "unknown")
        self.assertEqual(len(got["doctor_failing"]), 1)


def held_view(**overrides):
    """A collected holds view with the attention inputs, quiet by default."""
    found = {
        "freeze_created": None,
        "pause_since": None,
        "hold_label": "hold",
        "hold_max_age_s": 14 * 86400,
        "rows": [],
        "repo_maps": {},
        "project_prefix": {},
    }
    found.update(overrides)
    return found


def held_row(repo, number, labels=(), priority="", age_s=0, extra=None):
    """One collected open board row with the attention inputs."""
    return {
        "repo": repo,
        "number": number,
        "labels": list(labels),
        "agent": "",
        "external": False,
        "priority": priority,
        "extra": dict(extra) if isinstance(extra, dict) else {},
        "tracker_updated_at": T0 - age_s,
    }


class HeldAttention(unittest.TestCase):
    def test_held_high_priority_and_long_held_rows_list(self):
        view = held_view(
            rows=[
                held_row("app", 7, ["hold", "priority:high"], "high", 100),
                held_row("app", 8, ["hold"], "low", 21 * 86400),
            ]
        )
        self.assertEqual(
            dashboard.held_attention(view, now=T0),
            [
                {"ref": "app#7", "reason": "priority high"},
                {"ref": "app#8", "reason": "held 21 days"},
            ],
        )

    def test_quiet_store_reads_empty(self):
        view = held_view(rows=[held_row("app", 7, ["hold"], "low", 100)])
        self.assertEqual(dashboard.held_attention(view, now=T0), [])

    def test_missing_source_reads_unknown(self):
        self.assertEqual(dashboard.held_attention(None, now=T0), "unknown")
        self.assertEqual(dashboard.held_attention(held_view(rows="unknown"), now=T0), "unknown")
        self.assertEqual(dashboard.held_attention(held_view(hold_label=None), now=T0), "unknown")

    def test_unreadable_clock_reads_unknown(self):
        view = held_view(rows=[held_row("app", 7, ["hold", "priority:high"], "high", 100)])
        self.assertEqual(dashboard.held_attention(view, now="soon"), "unknown")
        self.assertEqual(dashboard.held_attention(view, now=True), "unknown")
        self.assertEqual(dashboard.held_attention(view, now=None), "unknown")

    def test_unreadable_window_reads_the_default(self):
        view = held_view(
            hold_max_age_s="junk",
            rows=[held_row("app", 8, ["hold"], "low", 21 * 86400)],
        )
        self.assertEqual(
            dashboard.held_attention(view, now=T0),
            [{"ref": "app#8", "reason": "held 21 days"}],
        )

    def test_board_rank_only_high_priority_flags(self):
        view = held_view(rows=[held_row("app", 7, ["hold"], "", 100, {"priority": "high"})])
        self.assertEqual(
            dashboard.held_attention(view, now=T0),
            [{"ref": "app#7", "reason": "priority high"}],
        )

    def test_attention_carries_the_held_rows(self):
        rows = [{"ref": "app#7", "reason": "priority high"}]
        got = dashboard.attention([], None, rows)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["held_attention"], rows)
        self.assertEqual(got["items"], [])

    def test_attention_reads_unknown_beside_missing_events(self):
        got = dashboard.attention(None, None, [])
        self.assertEqual(got["state"], "unknown")
        self.assertEqual(got["held_attention"], [])


class PlanBand(unittest.TestCase):
    def test_unknown_when_drive_missing(self):
        got = dashboard.plan_projection(None, T0)
        self.assertEqual(got["state"], "unknown")
        self.assertEqual(got["next"], "unknown")

    def test_names_next_pass_from_last_pass(self):
        drive = {"last_pass_at": T0 - 100, "starts_remaining": 2, "skipped_by_reason": {}}
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertTrue(got["next_pass_in_s"] is not None and got["next_pass_in_s"] >= 0)
        self.assertTrue(len(got["next"]) >= 1)

    def test_counts_down_from_the_pass_end_not_the_pass_start(self):
        drive = {
            "last_pass_at": T0 - 400,
            "last_pass_end_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["next_pass_in_s"], dashboard.PLAN_PASS_S - 100)

    def test_a_running_pass_falls_back_to_the_pass_start(self):
        drive = {
            "last_pass_at": T0 - 100,
            "last_pass_end_at": None,
            "starts_remaining": 2,
            "skipped_by_reason": {},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["next_pass_in_s"], dashboard.PLAN_PASS_S - 100)

    def test_a_pass_running_past_the_gap_reads_unknown(self):
        drive = {
            "last_pass_at": T0 - 400,
            "last_pass_end_at": None,
            "starts_remaining": 2,
            "skipped_by_reason": {},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertIsNone(got["next_pass_in_s"])

    def test_a_wrong_typed_pass_end_falls_back_to_the_pass_start(self):
        drive = {
            "last_pass_at": T0 - 100,
            "last_pass_end_at": "soon",
            "starts_remaining": 2,
            "skipped_by_reason": {},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["next_pass_in_s"], dashboard.PLAN_PASS_S - 100)

    def test_a_configured_gap_moves_the_countdown(self):
        drive = {
            "last_pass_at": T0 - 100,
            "last_pass_end_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {},
            "pass_gap_s": 1800,
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["next_pass_in_s"], 1700)

    def test_a_running_pass_past_a_configured_gap_reads_unknown(self):
        drive = {
            "last_pass_at": T0 - 100,
            "last_pass_end_at": None,
            "starts_remaining": 2,
            "skipped_by_reason": {},
            "pass_gap_s": 60,
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertIsNone(got["next_pass_in_s"])

    def test_a_broken_gap_falls_back_to_the_shipped_gap(self):
        for gap in ("soon", True, None, -5, float("nan")):
            with self.subTest(gap=gap):
                drive = {
                    "last_pass_at": T0 - 100,
                    "last_pass_end_at": T0 - 100,
                    "starts_remaining": 2,
                    "skipped_by_reason": {},
                    "pass_gap_s": gap,
                }
                got = dashboard.plan_projection(drive, T0)
                self.assertEqual(got["next_pass_in_s"], dashboard.PLAN_PASS_S - 100)

    def test_a_zero_gap_pins_the_countdown_at_zero(self):
        drive = {
            "last_pass_at": T0 - 100,
            "last_pass_end_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {},
            "pass_gap_s": 0,
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["next_pass_in_s"], 0)

    def test_waits_name_skip_reasons(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {"quota": 3},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertIn("quota", got["waits"])

    def test_several_skips_sort_and_cap_the_next_list(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 5,
            "skipped_by_reason": {"quota": 3, "cap": 1, "hold": 2, "lock": 1},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["waits"], ["cap", "hold", "lock", "quota"])
        self.assertEqual(len(got["next"]), 3)
        self.assertEqual([item["waits"] for item in got["next"]], ["cap", "hold", "lock"])

    def test_no_starts_left_means_empty_next(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 0,
            "skipped_by_reason": {"quota": 3},
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["next"], [])

    def test_wrong_shaped_source_reads_error_not_ready(self):
        for bad in ("oops", ["last_pass_at"], 42):
            got = dashboard.plan_projection(bad, T0)
            self.assertEqual(got["state"], "error", repr(bad))

    def test_waits_name_ticket_and_reason(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {"cap": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            got["next"][0],
            {
                "what": "start",
                "ticket": "app#7",
                "tickets": ["app#7"],
                "waits": "day cap reached (1 of 1 today), not started",
                "count": 1,
            },
        )

    def test_missing_ticket_and_reason_read_unknown(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {},
            "waits": [{"ticket": None, "reason": None}],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(
            got["next"][0],
            {
                "what": "start",
                "ticket": "unknown ticket",
                "tickets": ["unknown ticket"],
                "waits": "unknown reason",
                "count": 1,
            },
        )
        self.assertEqual(got["waits"], ["unknown reason"])

    def test_empty_ticket_and_reason_read_unknown(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {},
            "waits": [{"ticket": "", "reason": ""}],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["next"][0]["ticket"], "unknown ticket")
        self.assertEqual(got["next"][0]["tickets"], ["unknown ticket"])
        self.assertEqual(got["next"][0]["waits"], "unknown reason")

    def test_prefix_only_reason_reads_unknown(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {"cap": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: ",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["next"][0]["ticket"], "app#7")
        self.assertEqual(got["next"][0]["waits"], "unknown reason")

    def test_reason_without_ticket_prefix_reads_verbatim(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": {"cap": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "day cap reached, holding new starts",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertEqual(got["next"][0]["ticket"], "app#7")
        self.assertEqual(got["next"][0]["waits"], "day cap reached, holding new starts")

    def test_identical_waits_collapse_with_a_count(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 5,
            "skipped_by_reason": {"cap": 2},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
                {
                    "ticket": "app#9",
                    "code": "cap",
                    "reason": "app#9: day cap reached (1 of 1 today), not started",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        rows = [row for row in got["next"] if row["ticket"] is not None]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticket"], "app#7")
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(rows[0]["tickets"], ["app#7", "app#9"])

    def test_distinct_waits_stay_separate_rows(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 5,
            "skipped_by_reason": {"cap": 1, "quota": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
                {
                    "ticket": "app#9",
                    "code": "quota",
                    "reason": "app#9: quota low, holding new starts",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        rows = [row for row in got["next"] if row["ticket"] is not None]
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["ticket"] for row in rows], ["app#7", "app#9"])

    def test_free_slots_start_next_pass(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 3,
            "skipped_by_reason": {"cap": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        fillers = [row for row in got["next"] if row["ticket"] is None]
        self.assertEqual(len(fillers), 1)
        self.assertEqual(fillers[0]["waits"], "slot free")
        self.assertEqual(fillers[0]["count"], 2)

    def test_wrong_shaped_waits_read_error(self):
        for bad in ("oops", ["app#7"]):
            drive = {
                "last_pass_at": T0 - 100,
                "starts_remaining": 2,
                "skipped_by_reason": {},
                "waits": bad,
            }
            got = dashboard.plan_projection(drive, T0)
            self.assertEqual(got["state"], "error", repr(bad))

    def test_bool_or_non_int_starts_remaining_reads_error(self):
        for bad in (True, False, "3", 2.5):
            drive = {
                "last_pass_at": T0 - 100,
                "starts_remaining": bad,
                "skipped_by_reason": {},
            }
            got = dashboard.plan_projection(drive, T0)
            self.assertEqual(got["state"], "error", repr(bad))

    def test_no_cap_lists_every_wait_with_no_filler(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": None,
            "skipped_by_reason": {"cap": 1},
            "waits": [
                {
                    "ticket": "app#7",
                    "code": "cap",
                    "reason": "app#7: day cap reached (1 of 1 today), not started",
                },
            ],
        }
        got = dashboard.plan_projection(drive, T0)
        self.assertEqual(got["state"], "ready")
        self.assertIsNone(got["starts_remaining"])
        self.assertEqual(len(got["next"]), 1)
        self.assertEqual(got["next"][0]["ticket"], "app#7")
        self.assertFalse(any(row["ticket"] is None for row in got["next"]))

    def test_wrong_shaped_counts_read_error_not_empty(self):
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": "lots",
            "skipped_by_reason": {"quota": 3},
        }
        self.assertEqual(dashboard.plan_projection(drive, T0)["state"], "error")
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": True,
            "skipped_by_reason": {"quota": 3},
        }
        self.assertEqual(dashboard.plan_projection(drive, T0)["state"], "error")
        drive = {
            "last_pass_at": T0 - 100,
            "starts_remaining": 2,
            "skipped_by_reason": ["quota"],
        }
        self.assertEqual(dashboard.plan_projection(drive, T0)["state"], "error")


class LocalTime(unittest.TestCase):
    def test_offset_is_an_int_and_iso_carries_it(self):
        self.assertIsInstance(dashboard.local_offset_s(T0), int)
        iso = dashboard.now_iso(T0)
        self.assertIsInstance(iso, str)
        self.assertRegex(iso, r"[+-]\d{2}:?\d{2}")


class CadenceAgreement(unittest.TestCase):
    """The plan countdown repeats the drive timer's gap: one fact, one place.

    `drive.TIMER_GAP` owns the installed gap; `drivestate.period_s`
    converts a configured `drive.period` and `PLAN_PASS_S` is the
    fallback, so these tests pin them to agree.
    """

    def test_plan_pass_matches_the_drive_timer(self):
        from korapy import drive

        self.assertEqual(drive.TIMER_GAP, "5min")
        self.assertEqual(dashboard.PLAN_PASS_S, 300)

    def test_a_non_default_gap_converts_to_seconds(self):
        from korapy import drive, drivestate

        self.assertEqual(drivestate.period_s(drive.TIMER_GAP), dashboard.PLAN_PASS_S)
        self.assertEqual(drivestate.period_s("30min"), 1800)
        self.assertEqual(drivestate.period_s("1min"), 60)


class BuildPanels(unittest.TestCase):
    """The new fields inside a built document: one reader, one test."""

    def build(self, **overrides):
        from korapy import snapshot
        from tests.test_snapshot import (
            HOST,
            config,
            doc_limits,
            doc_pressure,
            quota_view,
            usage,
            view,
        )

        params = {
            "now": T0,
            "host": HOST,
            "registry_view": view(),
            "quota_view": quota_view(),
            "settings": config(),
            "usage_fn": usage,
            "drive_view": None,
            "resources_view": snapshot.resources_section(
                view(),
                HOST,
                doc_limits(),
                doc_pressure(),
                [],
                lambda *args: None,
                live_by_owner={},
                project_names=set(),
            ),
            "events_view": None,
        }
        params.update(overrides)
        return snapshot.build(**params)

    def test_attention_ready_lists_questions_and_merges(self):
        doc = self.build(
            events_view=[
                {"kind": "question", "ref": "r#1", "question": "ship it?"},
                {"kind": "held-merge", "ref": "r#2", "reason": "checks"},
                {"kind": "coordinator-review", "ref": "r#3"},
            ]
        )
        attention = doc["attention"]
        self.assertEqual(attention["state"], "ready")
        self.assertEqual(len(attention["needs_decision"]), 1)
        self.assertIn("ship it?", attention["needs_decision"][0]["question"])
        self.assertEqual(len(attention["ready_to_merge"]), 1)
        self.assertEqual(attention["coordinator_handled"], 1)

    def test_attention_carries_failing_doctor_rows(self):
        doc = self.build(
            events_view=[],
            doctor_view=[
                {"name": "deps:x", "status": "fail", "detail": "gone", "fix": "install x"}
            ],
        )
        self.assertEqual(
            doc["attention"]["doctor_failing"],
            [{"name": "deps:x", "detail": "gone", "fix": "install x"}],
        )

    def test_attention_unknown_when_no_queue(self):
        self.assertEqual(self.build()["attention"]["state"], "unknown")

    def test_attention_error_when_queue_broken(self):
        doc = self.build(events_view=ValueError("queue gone"))
        self.assertEqual(doc["attention"]["state"], "error")

    def test_plan_unknown_when_no_drive(self):
        plan = self.build()["plan"]
        self.assertEqual(plan["state"], "unknown")
        self.assertEqual(plan["next"], "unknown")

    def test_plan_ready_names_waits_and_next_pass(self):
        doc = self.build(
            drive_view={
                "last_pass_at": T0 - 100,
                "starts_remaining": 2,
                "skipped_by_reason": {"quota": 1},
            }
        )
        plan = doc["plan"]
        self.assertEqual(plan["state"], "ready")
        self.assertIn("quota", plan["waits"])
        self.assertTrue(isinstance(plan["next_pass_in_s"], int) and plan["next_pass_in_s"] >= 0)

    def test_quota_honesty_merged_per_provider(self):
        provider = self.build()["quota"]["providers"]["provider-a"]
        self.assertEqual(provider["source"], "measured")
        self.assertFalse(provider["read_failed"])

    def test_header_carries_the_local_offset(self):
        header = self.build()["fleet_header"]
        self.assertIsInstance(header["tz_offset_s"], int)
        self.assertIsInstance(header["now_iso"], str)


class ActivityPhrase(unittest.TestCase):
    """The Agents screen's safe phrase: a tool plus a basename, never a secret."""

    def test_plain_words_pass_through(self):
        self.assertEqual(dashboard.activity("waiting on checks"), "waiting on checks")
        self.assertEqual(dashboard.activity("working"), "working")

    def test_missing_or_empty_reads_unknown(self):
        self.assertEqual(dashboard.activity(None), "unknown")
        self.assertEqual(dashboard.activity(""), "unknown")
        self.assertEqual(dashboard.activity("   \n  "), "unknown")
        self.assertEqual(dashboard.activity("unknown"), "unknown")

    def test_only_the_first_line_counts(self):
        self.assertEqual(dashboard.activity("testing things\nsecond line"), "testing things")

    def test_absolute_home_paths_keep_only_the_basename(self):
        # Lowercase /users keeps the staged-line scan quiet; the
        # cleaning treats every absolute path alike, home or not.
        got = dashboard.activity("pytest /users/someone/work/proj/tests/test_x.py -x")
        self.assertEqual(got, "pytest test_x.py -x")
        self.assertNotIn("/users/", got)
        self.assertNotIn("someone", got)

    def test_home_directories_never_name_the_user(self):
        sep = "/"
        # Built, never literal: the staged-line scan refuses a home-dir
        # line with a user name in it, even a generic one.
        home = sep + "home" + sep + "someone"
        users = sep + "Users" + sep + "someone"
        for doing in (home, users, "~", "~someone"):
            with self.subTest(doing=doing):
                got = dashboard.activity(f"ls {doing}")
                self.assertNotIn("someone", got)
                self.assertNotIn("~", got)

    def test_home_directories_match_case_insensitively(self):
        sep = "/"
        # Built, never literal, like the canonical spellings above: a
        # non-canonical case must still read as a home directory, so
        # the user name never survives as a basename.
        upper = sep + "HOME" + sep + "someone"
        got = dashboard.activity(f"ls {upper}")
        self.assertEqual(got, "ls")
        self.assertNotIn("someone", got)

    def test_authorization_headers_are_dropped_with_their_value(self):
        got = dashboard.activity('gh api --header "Authorization: Bearer hunter2" repos')
        self.assertNotIn("Authorization", got)
        self.assertNotIn("Bearer", got)
        self.assertNotIn("REDACTED", got)
        self.assertEqual(got, "gh api --header repos")

    def test_credentialed_urls_and_query_tokens_are_dropped(self):
        got = dashboard.activity("curl https://user:pass@example.com/api?token=abc repos")
        self.assertNotIn("pass", got)
        self.assertNotIn("token", got)
        self.assertIn("curl", got)
        self.assertIn("repos", got)

    def test_bare_key_assignments_are_dropped(self):
        for doing in ("migrate key=7f3a9c live", "migrate KEY=7f3a9c live"):
            with self.subTest(doing=doing):
                got = dashboard.activity(doing)
                self.assertEqual(got, "migrate live")
                self.assertNotIn("key", got.lower())
                self.assertNotIn("7f3a9c", got)

    def test_key_like_words_without_a_secret_keep_their_value(self):
        self.assertEqual(dashboard.activity("run monkey=x"), "run monkey=x")

    def test_long_base64_blobs_are_dropped(self):
        blob = "dGhpcyBpcyBhIHZlcnkgbG9uZyBiYXNlNjQgZW5jb2RlZCBzdHJpbmcgdGhhdDEyMw"
        got = dashboard.activity(f"run {blob} dothing")
        self.assertNotIn(blob, got)
        self.assertIn("run", got)
        self.assertIn("dothing", got)

    def test_a_short_hex_suffix_survives(self):
        got = dashboard.activity("review deadbeef0123")
        self.assertIn("deadbeef0123", got)

    def test_a_forty_char_hex_token_is_dropped(self):
        token = "abcdef1234" * 4
        self.assertEqual(len(token), 40)
        self.assertEqual(dashboard.activity(token), "unknown")
        got = dashboard.activity(f"run {token} dothing")
        self.assertNotIn(token, got)
        self.assertEqual(got, "run dothing")

    def test_a_thirty_two_char_mixed_token_is_dropped(self):
        token = "abcdef1234" * 3 + "ab"
        self.assertEqual(len(token), 32)
        self.assertEqual(dashboard.activity(token), "unknown")

    def test_short_provider_tokens_are_dropped(self):
        # Built, never literal: the staged-line scan refuses anything
        # token-shaped, even a fake one. Each piece alone is clean.
        short = "".join(["gh", "p_", "abcDEF1234567890"])
        sibling = "".join(["gh", "o_", "xyz987"])
        long = "".join(["github_pat_", "ExampleBody99"])
        for token in (short, sibling, long):
            with self.subTest(token=token[:8]):
                self.assertEqual(dashboard.activity(token), "unknown")
                self.assertEqual(dashboard.activity(f"run {token} deploy"), "run deploy")
                self.assertNotIn(token, dashboard.activity(f"run {token} deploy"))

    def test_windows_paths_keep_only_the_basename(self):
        got = dashboard.activity("python -m pytest C:\\Users\\someone\\proj\\test_x.py")
        self.assertEqual(got, "python -m pytest test_x.py")
        self.assertNotIn("someone", got)
        self.assertNotIn("\\", got)

    def test_test_node_ids_keep_the_file(self):
        got = dashboard.activity("pytest tests/test_x.py::TestX::test_y -x")
        self.assertEqual(got, "pytest test_x.py -x")

    def test_everything_dropped_reads_unknown(self):
        self.assertEqual(dashboard.activity("Authorization: hunter2"), "unknown")

    def test_the_phrase_never_passes_forty_characters(self):
        got = dashboard.activity(
            "pytest tests/test_snapshot_long_named_fixture.py -x --tb=short -q"
        )
        self.assertLessEqual(len(got), dashboard.ACTIVITY_MAX)
        self.assertTrue(got.startswith("pytest"))
        self.assertNotIn("/", got)

    def test_no_absolute_path_survives(self):
        for doing in (
            "pytest /tmp/x.py",
            "run ~/work/run.sh now",
            "edit C:/proj/main.py please",
        ):
            with self.subTest(doing=doing):
                got = dashboard.activity(doing)
                self.assertNotIn("/", got.replace(" ", ""))
                self.assertNotIn("\\", got)
                self.assertLessEqual(len(got), dashboard.ACTIVITY_MAX)


class LongRunning(unittest.TestCase):
    """The long-runner verdict over fake run histories."""

    def test_short_run_under_typical_is_not_long(self):
        typical, long = dashboard.long_running(100, [3600.0] * 12, [3600.0] * 12, 10800)
        self.assertEqual(typical, 7200.0)
        self.assertFalse(long)

    def test_run_past_typical_is_long(self):
        typical, long = dashboard.long_running(8000, [3600.0] * 12, [3600.0] * 12, 10800)
        self.assertEqual(typical, 7200.0)
        self.assertTrue(long)

    def test_run_exactly_at_typical_is_not_long(self):
        _, long = dashboard.long_running(7200.0, [3600.0] * 12, [], 10800)
        self.assertFalse(long)

    def test_the_verdict_is_the_largest_of_twice_median_p90_and_floor(self):
        typical, _ = dashboard.long_running(10, [100.0] * 12, [], 10800)
        self.assertEqual(typical, 1800)
        typical, _ = dashboard.long_running(10, [2000.0] * 12, [], 10800)
        self.assertEqual(typical, 4000.0)

    def test_the_verdict_trusts_the_role_across_projects_below_ten_runs(self):
        _, own_long = dashboard.long_running(3700, [100.0] * 5, [], 10800)
        self.assertFalse(own_long)
        _, wide_long = dashboard.long_running(3700, [100.0] * 5, [100.0] * 20, 10800)
        self.assertTrue(wide_long)

    def test_a_thin_project_history_still_counts_when_the_role_is_wide(self):
        _, long = dashboard.long_running(3700, [100.0] * 5, [3600.0] * 20, 10800)
        self.assertFalse(long)

    def test_ten_runs_stay_on_the_project_and_role(self):
        _, long = dashboard.long_running(3700, [100.0] * 10, [3600.0] * 20, 10800)
        self.assertTrue(long)

    def test_only_the_last_fifty_runs_count(self):
        history = [100.0] * 60 + [3600.0] * 50
        typical, _ = dashboard.long_running(10, history, [], 10800)
        self.assertEqual(typical, 7200.0)

    def test_unreadable_running_time_is_never_long_but_keeps_typical(self):
        typical, long = dashboard.long_running(None, [100.0] * 12, [], 10800)
        self.assertEqual(typical, 1800)
        self.assertFalse(long)

    def test_no_history_falls_back_to_eighty_percent_of_the_limit(self):
        typical, past = dashboard.long_running(9000, [], [], 10800)
        self.assertIsNone(typical)
        self.assertTrue(past)
        _, under = dashboard.long_running(8000, [], [], 10800)
        self.assertFalse(under)
        _, exact = dashboard.long_running(8640, [], [], 10800)
        self.assertFalse(exact)

    def test_no_history_and_no_limit_is_never_long(self):
        for limit in (None, 0, -5, "3h"):
            with self.subTest(limit=limit):
                self.assertEqual(dashboard.long_running(10**9, [], [], limit), (None, False))


class AgentsSummary(unittest.TestCase):
    """The header counts, computed once on the server."""

    def test_counts_group_live_and_stale_rows_but_skip_finished(self):
        summary = dashboard.agents_summary(
            [
                {"state": "live", "role": "worker", "status": "running"},
                {"state": "live", "role": "worker", "status": "quiet"},
                {"state": "stale", "role": "reviewer", "status": "lost"},
                {"state": "live", "role": "reviewer", "status": "failed"},
                {"state": "finished", "role": "worker", "status": "ended"},
            ]
        )
        self.assertEqual(
            summary,
            {
                "by_role": {"worker": 2, "reviewer": 2},
                "by_status": {"running": 1, "quiet": 1, "lost": 1, "failed": 1},
                "long": 0,
            },
        )

    def test_missing_roles_and_statuses_count_as_unknown(self):
        summary = dashboard.agents_summary([{"state": "live"}])
        self.assertEqual(
            summary, {"by_role": {"unknown": 1}, "by_status": {"unknown": 1}, "long": 0}
        )

    def test_non_rows_and_empty_inputs_count_nothing(self):
        self.assertEqual(dashboard.agents_summary([]), {"by_role": {}, "by_status": {}, "long": 0})
        self.assertEqual(
            dashboard.agents_summary(None), {"by_role": {}, "by_status": {}, "long": 0}
        )
        self.assertEqual(
            dashboard.agents_summary([None, {"state": "finished"}]),
            {"by_role": {}, "by_status": {}, "long": 0},
        )

    def test_long_counts_only_running_and_quiet_rows(self):
        summary = dashboard.agents_summary(
            [
                {"state": "live", "role": "worker", "status": "running", "long": True},
                {"state": "live", "role": "worker", "status": "quiet", "long": True},
                {"state": "live", "role": "worker", "status": "running", "long": False},
                {"state": "stale", "role": "worker", "status": "lost", "long": True},
                {"state": "live", "role": "worker", "status": "failed", "long": True},
                {"state": "finished", "role": "worker", "status": "ended", "long": True},
                {"state": "live", "role": "worker", "long": True},
            ]
        )
        self.assertEqual(summary["long"], 2)


class DoingTiers(unittest.TestCase):
    """Ticket 2217: doing names the ticket's standing, never the raw command."""

    def test_fresh_note_wins_over_busy_command_and_ticket(self):
        got = dashboard.agent_state(
            entry(note="07-08 captured and annotated pages wired", last_seen=T0 - 10),
            "live",
            T0,
            command={"name": "docker run --rm --user 1000:1000 -v", "age_s": 840},
            ticket={"stage": "working", "round": 0, "pull": None, "wait": None},
        )
        self.assertEqual(got["doing"], "07-08 captured and annotated pages wired")
        self.assertEqual(got["doing_source"], "note")

    def test_fresh_bound_defaults_to_twenty_minutes(self):
        self.assertEqual(dashboard.NOTE_FRESH_S, 1200)
        fresh = dashboard.agent_state(entry(note="implementing", last_seen=T0 - 1200), "live", T0)
        self.assertEqual(fresh["doing"], "implementing")
        stale = dashboard.agent_state(entry(note="implementing", last_seen=T0 - 1201), "live", T0)
        self.assertTrue(stale["doing"].startswith("note 20 min old: implementing"))

    def test_stale_note_shows_its_age_beside_the_sentence(self):
        got = dashboard.agent_state(
            entry(note="fixing review findings", last_seen=T0 - 7200),
            "live",
            T0,
            command={"name": "make check", "age_s": 840},
            ticket={"stage": "fixing", "round": 2, "pull": 1012, "wait": None},
            ci="red",
        )
        self.assertEqual(
            got["doing"],
            "note 2 h old: fixing review findings; CI red on PR 1012, fixing, round 2",
        )
        self.assertEqual(got["doing_source"], "note")

    def test_stale_note_falls_back_to_the_humanized_command(self):
        got = dashboard.agent_state(
            entry(note="wiring pages", last_seen=T0 - 7200),
            "live",
            T0,
            command={"name": "sh -c gh pr checks 1021 --watch", "age_s": 840},
        )
        self.assertEqual(got["doing"], "note 2 h old: wiring pages; waiting for CI checks, 14 min")

    def test_stale_note_alone_shows_its_age(self):
        got = dashboard.agent_state(entry(note="wiring pages", last_seen=T0 - 7200), "live", T0)
        self.assertEqual(got["doing"], "note 2 h old: wiring pages")

    def test_note_with_unreadable_age_reads_age_unknown(self):
        got = dashboard.agent_state(entry(note="wiring pages", last_seen="soon"), "live", T0)
        self.assertEqual(got["doing"], "note age unknown: wiring pages")

    def test_derived_sentence_beats_the_busy_command(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "sh -c gh pr checks 1021 --watch", "age_s": 300},
            ticket={"stage": "in review", "round": 0, "pull": 1021, "wait": None},
        )
        self.assertEqual(got["doing"], "PR 1021 open, CI running, round 0")
        self.assertEqual(got["doing_source"], "ticket")

    def test_humanized_command_beats_unknown(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "docker run --rm --user 1000:1000 -v", "age_s": 840},
        )
        self.assertEqual(got["doing"], "container build or test, 14 min")
        self.assertEqual(got["doing_source"], "command")

    def test_unknown_command_reads_running_a_command(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "python suiteguard.py calls.log git -c", "age_s": 840},
        )
        self.assertEqual(got["doing"], "running a command, 14 min")
        self.assertNotIn("/", got["doing"])
        self.assertNotIn("--", got["doing"])

    def test_make_command_names_its_target_never_flags(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "make check", "age_s": 840},
        )
        self.assertEqual(got["doing"], "running make check, 14 min")
        flagged = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "make -C subdir check", "age_s": 60},
        )
        self.assertEqual(flagged["doing"], "running make check, 1 min")
        self.assertNotIn("--", flagged["doing"])
        self.assertNotIn("-C", flagged["doing"])

    def test_checks_watch_names_ci_never_argv(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "sh -c gh pr checks 1021 --watch", "age_s": 840},
        )
        self.assertEqual(got["doing"], "waiting for CI checks, 14 min")
        self.assertNotIn("gh", got["doing"])
        self.assertNotIn("--watch", got["doing"])

    def test_broken_command_still_reads_unknown_and_idle(self):
        for bad in (None, {}, {"name": "", "age_s": 1}, {"name": "x", "age_s": "soon"}):
            got = dashboard.agent_state(entry(note="", last_seen=T0 - 900), "live", T0, command=bad)
            self.assertEqual(got["derived"], "idle", repr(bad))
            self.assertEqual(got["doing"], "unknown", repr(bad))
            self.assertEqual(got["doing_source"], "unknown", repr(bad))

    def test_sentence_shapes(self):
        cases = [
            (
                {"stage": "in review", "round": 0, "pull": 1021, "wait": None},
                {"ci": "running"},
                "PR 1021 open, CI running, round 0",
            ),
            (
                {"stage": "fixing", "round": 2, "pull": 1012, "wait": None},
                {"ci": "red"},
                "CI red on PR 1012, fixing, round 2",
            ),
            (
                {"stage": "in review", "round": 1, "pull": None, "wait": None},
                {"reviewer_live": True},
                "in review, reviewer running, round 1",
            ),
            (
                {"stage": "in review", "round": 1, "pull": 7, "wait": None},
                {"reviewer_live": True},
                "PR 7 open, reviewer running, round 1",
            ),
            (
                {"stage": "queued", "round": 0, "pull": None, "wait": "day cap reached"},
                {},
                "waiting for a free slot, round 0",
            ),
            (
                {"stage": "merged", "round": 3, "pull": 99, "wait": None},
                {},
                "PR 99 merged",
            ),
            (
                {"stage": "working", "round": 1, "pull": None, "wait": None},
                {},
                "working, round 1",
            ),
        ]
        for ticket, extra, want in cases:
            with self.subTest(ticket=ticket, extra=extra):
                self.assertEqual(dashboard.describe_ticket(ticket, **extra), want)

    def test_sentence_shapes_fit_the_doing_column(self):
        tickets = [
            {"stage": "in review", "round": 12, "pull": 99999, "wait": None},
            {"stage": "fixing", "round": 2, "pull": 99999, "wait": None},
            {"stage": "shipping", "round": 10, "pull": 99999, "wait": None},
        ]
        for ticket in tickets:
            for ci in (None, "running", "red", "green"):
                sentence = dashboard.describe_ticket(ticket, ci=ci)
                with self.subTest(ticket=ticket, ci=ci):
                    self.assertIsNotNone(sentence)
                    self.assertLessEqual(len(sentence), 40, sentence)
        self.assertLessEqual(len("container build or test, 59 min"), 40)
        self.assertLessEqual(len("waiting for CI checks, 59 min"), 40)

    def test_humanized_tiers_never_carry_raw_argv(self):
        raws = [
            "docker run --rm --user 1000:1000 -v /tmp/x",
            "sh -c gh pr checks 1021 --watch",
            "make check",
            "python suiteguard.py calls.log git -c",
        ]
        for raw in raws:
            with self.subTest(raw=raw):
                phrase = dashboard.human_command({"name": raw, "age_s": 840})
                self.assertIsNotNone(phrase)
                self.assertNotIn("docker run", phrase)
                self.assertNotIn("/", phrase)
                self.assertNotIn("--", phrase)

    def test_unreadable_ticket_reads_no_sentence(self):
        for bad in (None, {}, {"stage": None, "round": None, "pull": None}):
            self.assertIsNone(dashboard.describe_ticket(bad), repr(bad))

    def test_long_stage_drops_before_the_number(self):
        sentence = dashboard.describe_ticket(
            {"stage": "a stage name far too long for any column", "round": 2, "pull": 1012},
            ci="red",
        )
        self.assertIsNotNone(sentence)
        self.assertLessEqual(len(sentence), 40, sentence)
        self.assertIn("1012", sentence)
        self.assertIn("round 2", sentence)

    def test_wrapped_make_still_names_its_target(self):
        for raw in ("sh -c make check", "sudo make check"):
            with self.subTest(raw=raw):
                phrase = dashboard.human_command({"name": raw, "age_s": 840})
                self.assertEqual(phrase, "running make check, 14 min")

    def test_negative_command_age_reads_no_command(self):
        self.assertIsNone(dashboard.human_command({"name": "make check", "age_s": -5}))
        self.assertIsNone(dashboard.human_command({"name": "make check", "age_s": -0.5}))
        self.assertIsNone(dashboard.human_command({"name": "make check", "age_s": -0.0}))
        self.assertIsNotNone(dashboard.human_command({"name": "make check", "age_s": 0.0}))
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            command={"name": "make check", "age_s": -5},
        )
        self.assertEqual(got["doing"], "unknown")
        self.assertEqual(got["doing_source"], "unknown")

    def test_make_long_option_value_never_reads_as_target(self):
        self.assertEqual(dashboard._make_target("make --directory subdir check".split()), "check")
        phrase = dashboard.human_command({"name": "make --directory subdir check", "age_s": 840})
        self.assertEqual(phrase, "running make check, 14 min")

    def test_make_long_flag_without_value_keeps_the_target(self):
        self.assertEqual(dashboard._make_target("make --silent check".split()), "check")
        self.assertEqual(
            dashboard._make_target("make --directory subdir --file path check".split()),
            "check",
        )

    def test_make_long_option_aliases_never_read_as_target(self):
        cases = [
            "make --makefile other.mk check",
            "make --what-if foo check",
            "make --new-file foo check",
            "make --assume-new foo check",
            "make --old-file foo check",
            "make --assume-old foo check",
            "make --eval something check",
            "make --jobserver-fds 3,4 check",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertEqual(dashboard._make_target(raw.split()), "check")

    def test_non_finite_ages_and_bounds_read_unusable(self):
        for bad in (float("inf"), float("nan")):
            with self.subTest(bad=bad):
                self.assertIsNone(dashboard.human_command({"name": "make check", "age_s": bad}))
        fresh = dashboard.agent_state(
            entry(note="implementing", last_seen=T0 - 10), "live", T0, note_fresh_s=float("inf")
        )
        self.assertEqual(fresh["doing"], "implementing")
        aged = dashboard.agent_state(
            entry(note="implementing", last_seen=T0 - 1300), "live", T0, note_fresh_s=float("inf")
        )
        self.assertTrue(aged["doing"].startswith("note 21 min old: "))

    def test_sentence_marks_busy_idle_rows_working(self):
        got = dashboard.agent_state(
            entry(note="", last_seen=T0 - 900),
            "live",
            T0,
            ticket={"stage": "working", "round": 1, "pull": None, "wait": None},
        )
        self.assertEqual(got["derived"], "working")
        self.assertEqual(got["doing"], "working, round 1")

    def test_non_live_rows_keep_the_old_note_or_unknown(self):
        command = {"name": "make check", "age_s": 840}
        ticket = {"stage": "working", "round": 1, "pull": 3, "wait": None}
        stale = dashboard.agent_state(
            entry(note="hello"), "stale", T0, command=command, ticket=ticket
        )
        self.assertEqual(stale["doing"], "hello")
        finished = dashboard.agent_state(
            entry(ended_at=T0 - 5, outcome="ok"), "finished", T0, command=command, ticket=ticket
        )
        self.assertEqual(finished["doing"], "unknown")


if __name__ == "__main__":
    unittest.main()
