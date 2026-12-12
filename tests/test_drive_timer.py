"""The user timer for `korapy drive`: unit text, state reads and the install step.

Everything runs against fakes at the single seams: a fake `run` for the
`systemctl` calls and a temporary `XDG_CONFIG_HOME` for the unit files,
so no test touches the manager, the network or the real home.
"""

import argparse
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from korapy import cli, drive, drivehub, drivestate, paths, units


def proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["systemctl"], returncode, stdout, stderr)


def home_env():
    """An env mapping whose systemd user dir is a fresh temp dir."""
    tmp = tempfile.mkdtemp(prefix="korapy-timer-home-")
    return {"XDG_CONFIG_HOME": os.path.join(tmp, "config")}


class UnitText(unittest.TestCase):
    def test_service_runs_a_oneshot_pass(self):
        text = drive.service_text()
        self.assertIn("Type=oneshot", text)
        self.assertIn("korapy drive", text)
        self.assertNotIn("--plan", text)

    def test_service_kills_a_hung_pass_past_the_start_timeout(self):
        text = drive.service_text()
        self.assertIn(f"TimeoutStartSec={drive.SERVICE_TIMEOUT_START_SEC}", text)

    def test_service_exec_uses_the_shipped_binary_by_default(self):
        text = drive.service_text()
        self.assertIn(drive.TIMER_KORAPY_BIN, text)
        self.assertIn("%h", text)

    def test_service_names_an_explicit_binary_when_given(self):
        text = drive.service_text("/opt/fleet/bin/korapy")
        self.assertIn("ExecStart=/opt/fleet/bin/korapy drive", text)

    def test_service_keeps_the_unit_binary_dir_on_path(self):
        # A user unit inherits the user manager's thin PATH (no
        # per-user bin dir), so the pass would find `korapy` (absolute
        # ExecStart) but no bare `muse` it spawns. The unit carries the
        # shipped bin dir first, then the system directories.
        text = drive.service_text()
        self.assertIn(
            "Environment=PATH=%h/.local/bin:"
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n",
            text,
        )

    def test_service_path_follows_an_explicit_binary_not_a_hard_coded_home(self):
        text = drive.service_text("/opt/fleet/bin/korapy")
        self.assertIn("Environment=PATH=/opt/fleet/bin:", text)
        self.assertNotIn("%h", text)

    def test_service_path_uses_only_specifiers_never_a_home_path(self):
        text = drive.service_text()
        self.assertNotIn("$HOME", text)
        self.assertNotIn(os.path.expanduser("~"), text)

    def test_timer_waits_for_a_gap_after_each_pass_instead_of_catching_up(self):
        text = drive.timer_text()
        self.assertIn(f"OnUnitInactiveSec={drive.TIMER_GAP}", text)
        self.assertNotIn("OnCalendar=", text)
        self.assertNotIn("Persistent=", text)

    def test_timer_and_service_share_one_basename(self):
        # systemd pairs foo.timer with foo.service by default, so the
        # timer text carries no Unit line: the shared basename is the
        # pairing, pinned here.
        self.assertEqual(drive.SERVICE_NAME, drive.TIMER_NAME.replace(".timer", ".service"))
        self.assertNotIn("Unit=", drive.timer_text())


class FailureHookProblem(unittest.TestCase):
    def test_a_fresh_install_has_a_complete_hook(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        drive.install_timer(env=env, run=run)
        self.assertIsNone(drive.failure_hook_problem(env=env))

    def test_a_service_predating_the_reporter_warns(self):
        env = home_env()
        service_path, _timer_path = drive.unit_paths(env=env)
        os.makedirs(os.path.dirname(service_path), exist_ok=True)
        with open(service_path, "w", encoding="utf-8") as handle:
            handle.write(
                "[Unit]\nDescription=run the korapy dispatch pass on its schedule\n"
                "\n[Service]\nType=oneshot\nExecStart=/bin/true\n"
            )
        problem = drive.failure_hook_problem(env=env)
        assert problem is not None
        self.assertIn(drive.FAIL_SERVICE_NAME, problem)
        self.assertIn("predates", problem)

    def test_a_hook_without_its_reporter_unit_warns(self):
        env = home_env()
        service_path, _timer_path = drive.unit_paths(env=env)
        os.makedirs(os.path.dirname(service_path), exist_ok=True)
        with open(service_path, "w", encoding="utf-8") as handle:
            handle.write(drive.service_text())
        problem = drive.failure_hook_problem(env=env)
        assert problem is not None
        self.assertIn(drive.FAIL_SERVICE_NAME, problem)

    def test_no_installed_service_warns_nothing(self):
        self.assertIsNone(drive.failure_hook_problem(env=home_env()))


class TimerDir(unittest.TestCase):
    def test_unit_files_live_in_the_systemd_user_dir(self):
        env = home_env()
        service_path, timer_path = drive.unit_paths(env)
        self.assertEqual(service_path, os.path.join(drive.timer_dir(env), drive.SERVICE_NAME))
        self.assertEqual(timer_path, os.path.join(drive.timer_dir(env), drive.TIMER_NAME))
        self.assertTrue(drive.timer_dir(env).endswith(os.path.join("systemd", "user")))

    def test_home_config_is_the_default_base(self):
        with mock.patch.object(os.path, "expanduser", return_value="/srv/user") as home:
            directory = drive.timer_dir({})
        home.assert_called_once_with("~/.config")
        self.assertEqual(directory, os.path.join("/srv/user", "systemd", "user"))

    def test_a_relative_config_base_is_ignored(self):
        with mock.patch.object(os.path, "expanduser", return_value="/srv/user"):
            directory = drive.timer_dir({"XDG_CONFIG_HOME": "relative/path"})
        self.assertEqual(directory, os.path.join("/srv/user", "systemd", "user"))

    def test_the_dir_agrees_with_the_paths_config_home(self):
        for env in (
            {},
            {"XDG_CONFIG_HOME": "/x/config"},
            {"XDG_CONFIG_HOME": "relative/path"},
            {"XDG_CONFIG_HOME": "/x/./config/"},
        ):
            with self.subTest(env=env):
                self.assertEqual(
                    drive.timer_dir(env),
                    os.path.join(paths.config_home(env), "systemd", "user"),
                )

    def test_the_dir_uses_the_same_home_fallback_as_paths(self):
        with mock.patch.object(os.path, "expanduser", return_value="/srv/user") as home:
            directory = drive.timer_dir({})
        home.assert_called_once_with("~/.config")
        self.assertEqual(directory, os.path.join("/srv/user", "systemd", "user"))


class TimerState(unittest.TestCase):
    def test_enabled_reads_as_enabled(self):
        self.assertEqual(drive.timer_state(run=lambda argv, timeout: proc("enabled\n")), "enabled")

    def test_enabled_runtime_reads_as_enabled(self):
        self.assertEqual(
            drive.timer_state(run=lambda argv, timeout: proc("enabled-runtime\n")),
            "enabled",
        )

    def test_disabled_reads_as_disabled(self):
        state = drive.timer_state(run=lambda argv, timeout: proc("disabled\n", returncode=1))
        self.assertEqual(state, "disabled")

    def test_masked_reads_as_masked(self):
        state = drive.timer_state(run=lambda argv, timeout: proc("masked\n", returncode=1))
        self.assertEqual(state, "masked")

    def test_masked_runtime_reads_as_masked(self):
        state = drive.timer_state(run=lambda argv, timeout: proc("masked-runtime\n", returncode=1))
        self.assertEqual(state, "masked")

    def test_static_states_read_as_disabled(self):
        for out in ("static\n", "indirect\n", "generated\n", "transient\n"):
            with self.subTest(out=out):
                state = drive.timer_state(run=lambda argv, timeout: proc(out, returncode=1))
                self.assertEqual(state, "disabled")

    def test_missing_variants_read_as_missing(self):
        for err in (
            "Failed to get unit file state for korapy-drive.timer.",
            "Unit korapy-drive.timer could not be found.",
            "No such file or directory",
        ):
            with self.subTest(err=err):
                state = drive.timer_state(run=lambda argv, timeout: proc("", err, 1))
                self.assertEqual(state, "missing")

    def test_an_unknown_answer_raises_with_exit_3(self):
        with self.assertRaises(units.Unreachable) as ctx:
            drive.timer_state(run=lambda argv, timeout: proc("mystery\n", returncode=1))
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_an_unknown_success_answer_raises_with_exit_3(self):
        with self.assertRaises(units.Unreachable) as ctx:
            drive.timer_state(run=lambda argv, timeout: proc("mystery\n"))
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_missing_unit_file_reads_as_missing(self):
        def run(argv, timeout):
            return proc("", "Failed to get unit file state for korapy-drive.timer.", 1)

        self.assertEqual(drive.timer_state(run=run), "missing")

    def test_an_unreachable_bus_raises_with_exit_3(self):
        def run(argv, timeout):
            return proc("", "Failed to connect to bus: no medium found.", 1)

        with self.assertRaises(units.Unreachable) as ctx:
            drive.timer_state(run=run)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_missing_systemctl_binary_raises_with_exit_3(self):
        def run(argv, timeout):
            raise OSError("no such file")

        with self.assertRaises(units.Unreachable):
            drive.timer_state(run=run)

    def test_a_seam_raise_is_unreachable(self):
        for error in (
            OSError("no manager on this host"),
            subprocess.TimeoutExpired(["systemctl"], 30),
        ):

            def run(argv, timeout, _error=error):
                raise _error

            with self.subTest(error=error), self.assertRaises(units.Unreachable) as ctx:
                drive.timer_state(run=run)
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_the_state_query_reaches_the_shared_run_step(self):
        seen = []

        def seam(argv, timeout):
            seen.append((argv, timeout))
            return proc("enabled\n")

        def stepped(seam_arg, argv, timeout):
            return seam(argv, timeout=timeout)

        with mock.patch.object(units, "run_step", side_effect=stepped) as reached:
            self.assertEqual(drive.timer_state(run=seam), "enabled")
        reached.assert_called_once_with(
            seam,
            ["systemctl", "--user", "is-enabled", drive.TIMER_NAME],
            drive.TIMER_TIMEOUT_S,
        )
        self.assertEqual(
            seen,
            [(["systemctl", "--user", "is-enabled", drive.TIMER_NAME], drive.TIMER_TIMEOUT_S)],
        )

    def test_an_absent_systemctl_is_unreachable_through_the_real_seam(self):
        empty = tempfile.mkdtemp(prefix="korapy-no-systemctl-")
        with mock.patch.dict(os.environ, {"PATH": empty}):
            with self.assertRaises(units.Unreachable) as ctx:
                drive.timer_state()
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_the_query_names_the_shipped_timer(self):
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("enabled\n")

        drive.timer_state(run=run)
        self.assertEqual(seen, [["systemctl", "--user", "is-enabled", drive.TIMER_NAME]])


class PeriodSetting(unittest.TestCase):
    def test_period_is_a_registered_setting_defaulting_to_the_shipped_gap(self):
        self.assertEqual(drive.settings.REGISTRY["drive.period"].default, drive.TIMER_GAP)

    def test_a_blank_period_is_rejected(self):
        with self.assertRaises(drive.settings.SettingsError):
            drive.settings.resolve(host={"drive.period": "  "}, project={}, env={})

    def test_timer_text_renders_a_given_period(self):
        text = drive.timer_text("10min")
        self.assertIn("OnUnitInactiveSec=10min", text)

    def test_timer_text_defaults_to_the_shipped_gap(self):
        self.assertIn(f"OnUnitInactiveSec={drive.TIMER_GAP}", drive.timer_text())

    def test_timer_text_refuses_a_blank_period(self):
        for period in ("", "   "):
            with self.assertRaises(drive.TimerError) as ctx:
                drive.timer_text(period)
            self.assertEqual(ctx.exception.exit_code, 4)

    def test_timer_text_refuses_old_calendar_cadences(self):
        for period in ("*:0/5", "*-*-* *:00:00", "hourly", "weekly"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.timer_text(period)
                self.assertEqual(ctx.exception.exit_code, 4)

    def test_old_calendar_cadences_are_rejected_as_a_setting(self):
        for period in ("*:0/5", "*-*-* *:00:00", "hourly"):
            with self.subTest(period=period):
                with self.assertRaises(drive.settings.SettingsError):
                    drive.settings.resolve(host={"drive.period": period}, project={}, env={})

    def test_plain_timespans_are_accepted(self):
        for period in ("5min", "90s", "1h 30min", "300", "1.5h"):
            with self.subTest(period=period):
                self.assertIn(f"OnUnitInactiveSec={period}", drive.timer_text(period))

    def test_nonsense_tokens_are_rejected_before_anything_is_written(self):
        for period in ("5 bananas", "-5min", "5min-", "min", "1h 30 bananas"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.timer_text(period)
                self.assertEqual(ctx.exception.exit_code, 4)
                with self.assertRaises(drive.settings.SettingsError):
                    drive.settings.resolve(host={"drive.period": period}, project={}, env={})

    def test_timer_text_refuses_control_characters(self):
        for period in ("5min\nPersistent=false", "hourly\tdaily"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.timer_text(period)
                self.assertEqual(ctx.exception.exit_code, 4)

    def test_a_period_with_control_characters_is_rejected(self):
        for period in ("5min\nPersistent=false", "hourly\tdaily"):
            with self.subTest(period=period):
                with self.assertRaises(drive.settings.SettingsError):
                    drive.settings.resolve(host={"drive.period": period}, project={}, env={})

    def test_timer_text_refuses_non_ascii_controls_and_separators(self):
        for period in ("hourly\u0085daily", "hourly\u2028daily", "hourly\u200bdaily"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.timer_text(period)
                self.assertEqual(ctx.exception.exit_code, 4)
                with self.assertRaises(drive.settings.SettingsError):
                    drive.settings.resolve(host={"drive.period": period}, project={}, env={})


class PeriodSeconds(unittest.TestCase):
    def test_the_shipped_gap_is_five_minutes_in_seconds(self):
        self.assertEqual(drivestate.period_s(drive.TIMER_GAP), 300)

    def test_plain_timespans_convert_to_seconds(self):
        cases = {
            "5min": 300,
            "30min": 1800,
            "1min": 60,
            "90s": 90,
            "300": 300,
            "1h": 3600,
            "1h 30min": 5400,
            "1.5h": 5400,
            "1min 30s": 90,
            "500ms": 0,
        }
        for period, seconds in cases.items():
            with self.subTest(period=period):
                self.assertEqual(drivestate.period_s(period), seconds)

    def test_nonsense_periods_raise_before_anything_is_written(self):
        for period in ("", "   ", "5 bananas", "-5min", "5min-", "min", "*:0/5"):
            with self.subTest(period=period):
                with self.assertRaises(ValueError):
                    drivestate.period_s(period)

    def test_every_accepted_gap_converts(self):
        for period in ("5min", "90s", "1h 30min", "300", "1.5h", "30min", "1min"):
            with self.subTest(period=period):
                drive.timer_text(period)
                self.assertGreater(drivestate.period_s(period), 0)


class InstallTimer(unittest.TestCase):
    def test_install_writes_both_units_then_reloads_and_enables(self):
        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        service_path, timer_path, changed = drive.install_timer(env=env, run=run)
        self.assertTrue(changed)
        for path in (service_path, timer_path):
            with open(path, encoding="utf-8") as handle:
                self.assertTrue(handle.read().strip())
        with open(service_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), drive.service_text())
        with open(timer_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), drive.timer_text())
        self.assertEqual(
            seen,
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", drive.TIMER_NAME],
            ],
        )

    def test_install_is_idempotent_over_an_existing_install(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        service_path, timer_path, first_changed = drive.install_timer(env=env, run=run)
        second_path, second_timer, second_changed = drive.install_timer(env=env, run=run)
        self.assertTrue(first_changed)
        self.assertFalse(second_changed)
        self.assertEqual((service_path, timer_path), (second_path, second_timer))

    def test_reinstall_reports_unchanged_and_skips_the_reload(self):
        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        drive.install_timer(env=env, run=run)
        seen.clear()
        service_path, timer_path, changed = drive.install_timer(env=env, run=run)
        self.assertFalse(changed)
        # Unchanged units need no reload, but the timer is still
        # ensured enabled and started.
        self.assertEqual(seen, [["systemctl", "--user", "enable", "--now", drive.TIMER_NAME]])

    def test_reinstall_updates_a_stale_unit_and_reports_the_change(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        service_path, _, first_changed = drive.install_timer(env=env, run=run)
        self.assertTrue(first_changed)
        # A unit from before the PATH line reads stale: reinstalling
        # (here under a new binary dir, like a moved install) rewrites
        # it and reports the change.
        _, _, changed = drive.install_timer(env=env, run=run, korapy_bin="/opt/fleet/bin/korapy")
        self.assertTrue(changed)
        with open(service_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), drive.service_text("/opt/fleet/bin/korapy"))

    def test_a_reload_failure_is_exit_4_naming_the_step(self):
        def run(argv, timeout):
            if argv[-1] == "daemon-reload":
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(drive.TimerError) as ctx:
            drive.install_timer(env=home_env(), run=run)
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertIn("daemon-reload", str(ctx.exception))

    def test_an_enable_failure_is_exit_4(self):
        def run(argv, timeout):
            if argv[0:2] == ["systemctl", "--user"] and argv[-1] == drive.TIMER_NAME:
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(drive.TimerError) as ctx:
            drive.install_timer(env=home_env(), run=run)
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_an_unreachable_bus_is_exit_3(self):
        def run(argv, timeout):
            return proc("", "Failed to connect to bus: refused.", 1)

        with self.assertRaises(units.Unreachable) as ctx:
            drive.install_timer(env=home_env(), run=run)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_seam_raise_is_unreachable(self):
        for error in (
            OSError("no manager on this host"),
            subprocess.TimeoutExpired(["systemctl"], 30),
        ):

            def run(argv, timeout, _error=error):
                raise _error

            with self.subTest(error=error), self.assertRaises(units.Unreachable) as ctx:
                drive.install_timer(env=home_env(), run=run)
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_an_absent_systemctl_is_unreachable_through_the_real_seam(self):
        empty = tempfile.mkdtemp(prefix="korapy-no-systemctl-")
        with mock.patch.dict(os.environ, {"PATH": empty}):
            with self.assertRaises(units.Unreachable) as ctx:
                drive.install_timer(env=home_env(), run=units.default_run)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_blank_period_writes_nothing_and_is_exit_4(self):
        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused period must not reach systemctl")

        for period in ("", "   "):
            with self.assertRaises(drive.TimerError) as ctx:
                drive.install_timer(env=env, run=run, period=period)
            self.assertEqual(ctx.exception.exit_code, 4)
        service_path, timer_path = drive.unit_paths(env=env)
        self.assertFalse(os.path.exists(service_path))
        self.assertFalse(os.path.exists(timer_path))

    def test_a_control_character_period_writes_nothing_and_is_exit_4(self):
        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused period must not reach systemctl")

        for period in ("5min\nPersistent=false", "hourly\tdaily"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.install_timer(env=env, run=run, period=period)
                self.assertEqual(ctx.exception.exit_code, 4)
        service_path, timer_path = drive.unit_paths(env=env)
        self.assertFalse(os.path.exists(service_path))
        self.assertFalse(os.path.exists(timer_path))

    def test_a_calendar_shaped_period_writes_nothing_and_is_exit_4(self):
        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused period must not reach systemctl")

        for period in ("*:0/5", "hourly"):
            with self.subTest(period=period):
                with self.assertRaises(drive.TimerError) as ctx:
                    drive.install_timer(env=env, run=run, period=period)
                self.assertEqual(ctx.exception.exit_code, 4)
        service_path, timer_path = drive.unit_paths(env=env)
        self.assertFalse(os.path.exists(service_path))
        self.assertFalse(os.path.exists(timer_path))

    def test_an_unwritable_home_is_exit_4(self):
        # A file where the unit dir belongs pins the exit code without
        # depending on who runs the suite.
        blocked = os.path.join(tempfile.mkdtemp(prefix="korapy-timer-blocked-"), "file")
        with open(blocked, "w", encoding="utf-8") as handle:
            handle.write("in the way")
        with self.assertRaises(drive.TimerError) as ctx2:
            drive.install_timer(
                env={"XDG_CONFIG_HOME": blocked}, run=lambda argv, timeout: proc("")
            )
        self.assertEqual(ctx2.exception.exit_code, 4)

    def test_install_creates_the_config_tree_owner_only_under_a_permissive_umask(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-timer-modes-")
        self.addCleanup(tmp.cleanup)
        env = {"XDG_CONFIG_HOME": os.path.join(tmp.name, "config")}

        def run(argv, timeout):
            return proc("")

        old = os.umask(0o022)
        try:
            drive.install_timer(env=env, run=run)
        finally:
            os.umask(old)
        base = env["XDG_CONFIG_HOME"]
        for part in (base, os.path.join(base, "systemd"), drive.timer_dir(env)):
            with self.subTest(part=part):
                self.assertEqual(os.stat(part).st_mode & 0o777, 0o700)


class InstallVerb(unittest.TestCase):
    def test_the_parser_knows_install_timer(self):
        args = cli.build_parser().parse_args(["drive", "install-timer"])
        self.assertEqual(args.drive_verb, "install-timer")
        self.assertFalse(args.plan)

    def test_a_bare_drive_still_means_a_pass(self):
        args = cli.build_parser().parse_args(["drive"])
        self.assertIsNone(args.drive_verb)

    def test_a_plan_still_parses(self):
        args = cli.build_parser().parse_args(["drive", "--plan"])
        self.assertTrue(args.plan)
        self.assertIsNone(args.drive_verb)

    def test_install_runs_only_through_the_verb(self):
        import io
        from contextlib import redirect_stdout

        with (
            mock.patch.object(drive, "install_timer", return_value=("/s", "/t", True)) as installed,
            mock.patch.object(drive.settings, "load", return_value={"drive.period": "5min"}),
        ):
            with redirect_stdout(io.StringIO()):
                code = drivehub.cmd_drive(
                    argparse.Namespace(plan=False, drive_verb="install-timer")
                )
        installed.assert_called_once_with(period="5min")
        self.assertEqual(code, 0)

    def test_install_resolves_the_period_from_settings(self):
        import io
        from contextlib import redirect_stdout

        with (
            mock.patch.object(drive, "install_timer", return_value=("/s", "/t", True)) as installed,
            mock.patch.object(drive.settings, "load", return_value={"drive.period": "10min"}),
        ):
            with redirect_stdout(io.StringIO()):
                code = drivehub.cmd_drive(
                    argparse.Namespace(plan=False, drive_verb="install-timer")
                )
        installed.assert_called_once_with(period="10min")
        self.assertEqual(code, 0)

    def test_install_with_unreadable_settings_is_exit_four(self):
        import io
        from contextlib import redirect_stderr

        with (
            mock.patch.object(
                drive, "install_timer", side_effect=AssertionError("must not install")
            ),
            mock.patch.object(
                drive.settings,
                "load",
                side_effect=drive.settings.SettingsError("host config: boom"),
            ),
        ):
            with redirect_stderr(io.StringIO()):
                code = drivehub.cmd_drive(
                    argparse.Namespace(plan=False, drive_verb="install-timer")
                )
        self.assertEqual(code, 4)

    def test_a_pass_never_reaches_the_install_step(self):
        with mock.patch.object(
            drive.board, "open_store", side_effect=drive.board.StoreError("no store")
        ):
            with mock.patch.object(
                drive, "install_timer", side_effect=AssertionError("must not install")
            ):
                code = drivehub.cmd_drive(argparse.Namespace(plan=True, drive_verb=None))
        self.assertEqual(code, 4)

    def test_plan_combined_with_install_is_a_usage_error(self):
        with mock.patch.object(
            drive, "install_timer", side_effect=AssertionError("must not install")
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, drive_verb="install-timer"))
        self.assertEqual(code, 4)

    def test_plan_after_the_verb_parses_and_is_a_usage_error(self):
        import io
        from contextlib import redirect_stderr

        args = cli.build_parser().parse_args(["drive", "install-timer", "--plan"])
        self.assertEqual(args.drive_verb, "install-timer")
        self.assertTrue(args.plan)
        with mock.patch.object(
            drive, "install_timer", side_effect=AssertionError("must not install")
        ):
            with redirect_stderr(io.StringIO()):
                code = drivehub.cmd_drive(args)
        self.assertEqual(code, 4)

    def test_plan_before_the_verb_survives_the_install_subparser(self):
        args = cli.build_parser().parse_args(["drive", "--plan", "install-timer"])
        self.assertEqual(args.drive_verb, "install-timer")
        self.assertTrue(args.plan)

    def test_install_reports_the_unit_paths(self):
        import io
        from contextlib import redirect_stdout

        out = io.StringIO()
        with (
            mock.patch.object(drive, "install_timer", return_value=("/u/svc", "/u/tmr", True)),
            mock.patch.object(drive.settings, "load", return_value={"drive.period": "5min"}),
        ):
            with redirect_stdout(out):
                code = drivehub.cmd_drive(
                    argparse.Namespace(plan=False, drive_verb="install-timer")
                )
        self.assertEqual(code, 0)
        self.assertIn("/u/svc", out.getvalue())
        self.assertIn(drive.TIMER_NAME, out.getvalue())

    def test_install_reports_installed_and_unchanged(self):
        import io
        from contextlib import redirect_stdout

        for changed, word in ((True, "installed"), (False, "unchanged")):
            out = io.StringIO()
            with (
                mock.patch.object(
                    drive, "install_timer", return_value=("/u/svc", "/u/tmr", changed)
                ),
                mock.patch.object(drive.settings, "load", return_value={"drive.period": "5min"}),
            ):
                with redirect_stdout(out):
                    code = drivehub.cmd_drive(
                        argparse.Namespace(plan=False, drive_verb="install-timer")
                    )
            self.assertEqual(code, 0)
            self.assertIn(f"{word} /u/svc", out.getvalue())
            self.assertIn(f"{word} /u/tmr", out.getvalue())
            self.assertIn(f"enabled {drive.TIMER_NAME}", out.getvalue())

    def test_install_writes_a_given_period(self):
        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        _, timer_path, _ = drive.install_timer(env=env, run=run, period="10min")
        with open(timer_path, encoding="utf-8") as handle:
            self.assertIn("OnUnitInactiveSec=10min", handle.read())

    def test_install_defaults_to_the_shipped_gap(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        _, timer_path, _ = drive.install_timer(env=env, run=run)
        with open(timer_path, encoding="utf-8") as handle:
            self.assertIn(f"OnUnitInactiveSec={drive.TIMER_GAP}", handle.read())

    def test_install_failure_maps_to_the_public_exit_codes(self):
        import io
        from contextlib import redirect_stderr

        for error, want in (
            (drive.TimerError("cannot write"), 4),
            (units.Unreachable("no bus"), 3),
        ):
            with (
                mock.patch.object(drive, "install_timer", side_effect=error),
                mock.patch.object(drive.settings, "load", return_value={"drive.period": "5min"}),
            ):
                with redirect_stderr(io.StringIO()):
                    code = drivehub.cmd_drive(
                        argparse.Namespace(plan=False, drive_verb="install-timer")
                    )
            self.assertEqual(code, want)


if __name__ == "__main__":
    unittest.main()
