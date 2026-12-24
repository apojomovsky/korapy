"""Operate the hub heartbeat between passes (ticket 865).

The one renewal path: `korapy hub install-timer` installs the
`korapy-hub-heartbeat` user units next to the drive timer, so a
`korapy hub heartbeat --once` beat fires every `hub.heartbeat_s`;
plus the daemon loop contract (refused configuration exits 4 at
once, a down hub retries every beat, Ctrl-C and SIGTERM exit 0).
Everything runs against fakes at the single seams: a fake `run`
for the `systemctl` calls and a temporary `XDG_CONFIG_HOME` for
the unit files, so no test touches the manager or the real home.
"""

import argparse
import os
import signal
import subprocess
import tempfile
import unittest
from unittest import mock


def proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["systemctl"], returncode, stdout, stderr)


def home_env():
    """An env mapping whose systemd user dir is a fresh temp dir."""
    tmp = tempfile.mkdtemp(prefix="korapy-heartbeat-home-")
    return {"XDG_CONFIG_HOME": os.path.join(tmp, "config")}


def heartbeat_values(**over):
    values = {
        "hub.url": "http://host-1:8000",
        "hub.host_id": "host-1",
        "hub.heartbeat_s": 30,
    }
    values.update(over)
    return values


def run_verb(args, fake_hub, store, values=None):
    """Run a hub heartbeat verb with every production seam faked."""
    from korapy import board as board_module
    from korapy import drive as drive_module
    from korapy import drivehub as drivehub_module
    from korapy import projects as projects_module
    from korapy import settings

    mode = drivehub_module.HubMode(fake_hub, "host-1")
    stops = []

    def fake_stopper(registered, *, mapping=None):
        def stop_unit(repo, number):
            stops.append((repo, number))
            return [f"stopped-{repo}-{number}"]

        return stop_unit

    with mock.patch.object(settings, "load", return_value=heartbeat_values(**(values or {}))):
        with mock.patch.object(board_module, "open_store", return_value=store):
            with mock.patch.object(drivehub_module, "hub_mode_for", return_value=mode):
                with mock.patch.object(projects_module, "load_all", return_value=[]):
                    with mock.patch.object(drive_module, "production_repo_maps", return_value={}):
                        with mock.patch.object(
                            drive_module,
                            "production_stopper",
                            side_effect=fake_stopper,
                        ):
                            return args.func(args), stops


def stored_board():
    import tempfile

    from tests.test_drive import stored
    from tests.test_drive_stuck import claimed

    tmp = tempfile.TemporaryDirectory(prefix="korapy-hub-beat-")
    store = stored(os.path.join(tmp.name, "board.sqlite"), [("app", 7, "open")])
    made = claimed(store, "app", 7)
    return tmp, store, made


class HeartbeatUnitsTest(unittest.TestCase):
    def test_service_runs_a_oneshot_once_beat(self):
        from korapy import hubcli

        text = hubcli.heartbeat_service_text()
        self.assertIn("Type=oneshot", text)
        self.assertIn("hub heartbeat --once", text)

    def test_service_is_not_the_long_lived_daemon(self):
        from korapy import hubcli

        text = hubcli.heartbeat_service_text()
        for line in text.splitlines():
            if line.startswith("ExecStart="):
                self.assertIn("--once", line)

    def test_service_exec_uses_the_shipped_binary_by_default(self):
        from korapy import drive, hubcli

        text = hubcli.heartbeat_service_text()
        self.assertIn(drive.TIMER_KORAPY_BIN, text)
        self.assertIn("%h", text)

    def test_service_names_an_explicit_binary_when_given(self):
        from korapy import hubcli

        text = hubcli.heartbeat_service_text("/opt/fleet/bin/korapy")
        self.assertIn("ExecStart=/opt/fleet/bin/korapy hub heartbeat --once", text)

    def test_service_keeps_the_unit_binary_dir_on_path(self):
        from korapy import hubcli

        text = hubcli.heartbeat_service_text()
        self.assertIn(
            "Environment=PATH=%h/.local/bin:"
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n",
            text,
        )

    def test_service_path_follows_an_explicit_binary(self):
        from korapy import hubcli

        text = hubcli.heartbeat_service_text("/opt/fleet/bin/korapy")
        self.assertIn("Environment=PATH=/opt/fleet/bin:", text)
        self.assertNotIn("%h", text)

    def test_timer_fires_every_heartbeat_s(self):
        from korapy import hubcli

        text = hubcli.heartbeat_timer_text(30)
        self.assertIn("OnUnitInactiveSec=30s", text)
        self.assertNotIn("OnCalendar=", text)
        self.assertNotIn("Persistent=", text)

    def test_timer_bakes_the_configured_gap(self):
        from korapy import hubcli

        self.assertIn("OnUnitInactiveSec=45s", hubcli.heartbeat_timer_text(45))

    def test_timer_refuses_a_nonpositive_beat(self):
        from korapy import drive, hubcli

        for beat_s in (0, -5, True):
            with self.subTest(beat_s=beat_s):
                with self.assertRaises(drive.TimerError) as ctx:
                    hubcli.heartbeat_timer_text(beat_s)
                self.assertEqual(ctx.exception.exit_code, 4)
                self.assertIn("hub.heartbeat_s", str(ctx.exception))

    def test_timer_and_service_share_one_basename(self):
        from korapy import hubcli

        self.assertEqual(
            hubcli.HEARTBEAT_SERVICE_NAME,
            hubcli.HEARTBEAT_TIMER_NAME.replace(".timer", ".service"),
        )
        self.assertNotIn("Unit=", hubcli.heartbeat_timer_text(30))

    def test_unit_paths_live_in_the_systemd_user_dir(self):
        from korapy import drive, hubcli

        env = home_env()
        service_path, timer_path = hubcli.heartbeat_unit_paths(env)
        self.assertEqual(
            service_path, os.path.join(drive.timer_dir(env), hubcli.HEARTBEAT_SERVICE_NAME)
        )
        self.assertEqual(
            timer_path, os.path.join(drive.timer_dir(env), hubcli.HEARTBEAT_TIMER_NAME)
        )

    def test_unit_names_differ_from_the_drive_units(self):
        from korapy import drive, hubcli

        self.assertNotEqual(hubcli.HEARTBEAT_TIMER_NAME, drive.TIMER_NAME)
        self.assertNotEqual(hubcli.HEARTBEAT_SERVICE_NAME, drive.SERVICE_NAME)


class InstallHeartbeatTimerTest(unittest.TestCase):
    def test_install_writes_both_units_then_reloads_and_enables(self):
        from korapy import hubcli

        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        service_path, timer_path = hubcli.install_heartbeat_timer(env=env, run=run, beat_s=30)
        with open(service_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), hubcli.heartbeat_service_text())
        with open(timer_path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), hubcli.heartbeat_timer_text(30))
        self.assertEqual(
            seen,
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", hubcli.HEARTBEAT_TIMER_NAME],
            ],
        )

    def test_a_refused_gap_writes_nothing_and_is_exit_4(self):
        from korapy import drive, hubcli

        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused gap must not reach systemctl")

        with self.assertRaises(drive.TimerError) as ctx:
            hubcli.install_heartbeat_timer(env=env, run=run, beat_s=0)
        self.assertEqual(ctx.exception.exit_code, 4)
        service_path, timer_path = hubcli.heartbeat_unit_paths(env=env)
        self.assertFalse(os.path.exists(service_path))
        self.assertFalse(os.path.exists(timer_path))

    def test_a_reload_failure_is_exit_4_naming_the_step(self):
        from korapy import drive, hubcli

        def run(argv, timeout):
            if argv[-1] == "daemon-reload":
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(drive.TimerError) as ctx:
            hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertIn("daemon-reload", str(ctx.exception))

    def test_an_enable_failure_is_exit_4(self):
        from korapy import drive, hubcli

        def run(argv, timeout):
            if argv[-1] == hubcli.HEARTBEAT_TIMER_NAME:
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(drive.TimerError) as ctx:
            hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_an_unreachable_bus_is_exit_3(self):
        from korapy import hubcli, units

        def run(argv, timeout):
            return proc("", "Failed to connect to bus: refused.", 1)

        with self.assertRaises(units.Unreachable) as ctx:
            hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_missing_systemctl_binary_is_exit_3(self):
        from korapy import hubcli, units

        def run(argv, timeout):
            return proc("", "systemctl: command not found", 127)

        with self.assertRaises(units.Unreachable) as ctx:
            hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_every_step_reaches_the_shared_run_step(self):
        from korapy import drive, hubcli, units

        def seam(argv, timeout):
            return proc("")

        with mock.patch.object(units, "run_step", side_effect=[proc(""), proc("")]) as reached:
            hubcli.install_heartbeat_timer(env=home_env(), run=seam, beat_s=30)
        self.assertEqual(
            reached.call_args_list,
            [
                mock.call(seam, ["systemctl", "--user", *step], drive.TIMER_TIMEOUT_S)
                for step in (
                    ["daemon-reload"],
                    ["enable", "--now", hubcli.HEARTBEAT_TIMER_NAME],
                )
            ],
        )

    def test_a_raise_on_the_second_step_is_exit_3(self):
        from korapy import hubcli, units

        def run(argv, timeout):
            if "enable" in argv:
                raise subprocess.TimeoutExpired(argv, timeout)
            return proc("")

        with self.assertRaises(units.Unreachable) as ctx:
            hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
        self.assertEqual(ctx.exception.exit_code, 3)
        self.assertIn("enable --now", str(ctx.exception))

    def test_an_unrunnable_systemctl_is_exit_3(self):
        from korapy import hubcli, units

        for error in (
            OSError("noexec"),
            subprocess.SubprocessError("broken"),
            subprocess.TimeoutExpired(["systemctl"], 30),
        ):
            with self.subTest(error=repr(error)):

                def run(argv, timeout, _error=error):
                    raise _error

                with self.assertRaises(units.Unreachable) as ctx:
                    hubcli.install_heartbeat_timer(env=home_env(), run=run, beat_s=30)
                self.assertEqual(ctx.exception.exit_code, 3)

    def test_an_unwritable_home_is_exit_4(self):
        from korapy import drive, hubcli

        blocked = os.path.join(tempfile.mkdtemp(prefix="korapy-beat-blocked-"), "file")
        with open(blocked, "w", encoding="utf-8") as handle:
            handle.write("in the way")
        with self.assertRaises(drive.TimerError) as ctx:
            hubcli.install_heartbeat_timer(
                env={"XDG_CONFIG_HOME": blocked},
                run=lambda argv, timeout: proc(""),
                beat_s=30,
            )
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_install_creates_the_config_tree_owner_only_under_a_permissive_umask(self):
        from korapy import drive, hubcli

        tmp = tempfile.TemporaryDirectory(prefix="korapy-beat-modes-")
        self.addCleanup(tmp.cleanup)
        env = {"XDG_CONFIG_HOME": os.path.join(tmp.name, "config")}

        def run(argv, timeout):
            return proc("")

        old = os.umask(0o022)
        try:
            hubcli.install_heartbeat_timer(env=env, run=run, beat_s=30)
        finally:
            os.umask(old)
        base = env["XDG_CONFIG_HOME"]
        for part in (base, os.path.join(base, "systemd"), drive.timer_dir(env)):
            with self.subTest(part=part):
                self.assertEqual(os.stat(part).st_mode & 0o777, 0o700)


class InstallHeartbeatVerbTest(unittest.TestCase):
    def parse(self, *argv):
        from korapy import cli

        return cli.build_parser().parse_args(["hub", *argv])

    def test_the_parser_knows_install_timer(self):
        args = self.parse("install-timer")
        self.assertEqual(args.hub_verb, "install-timer")

    def test_install_runs_the_heartbeat_install_with_the_configured_gap(self):
        import io
        from contextlib import redirect_stdout

        from korapy import hubcli
        from korapy import settings as settings_module

        with (
            mock.patch.object(
                hubcli, "install_heartbeat_timer", return_value=("/s", "/t")
            ) as installed,
            mock.patch.object(settings_module, "load", return_value=heartbeat_values()),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = hubcli.cmd_install_heartbeat_timer(argparse.Namespace())
        installed.assert_called_once_with(beat_s=30)
        self.assertEqual(code, 0)
        self.assertIn("/s", out.getvalue())
        self.assertIn("/t", out.getvalue())

    def test_install_without_a_hub_url_is_a_usage_error_that_installs_nothing(self):
        from korapy import hubcli
        from korapy import settings as settings_module

        with (
            mock.patch.object(
                settings_module, "load", return_value=heartbeat_values(**{"hub.url": ""})
            ),
            mock.patch.object(hubcli, "install_heartbeat_timer") as installed,
        ):
            self.assertEqual(hubcli.cmd_install_heartbeat_timer(argparse.Namespace()), 4)
        installed.assert_not_called()

    def test_install_without_a_host_id_is_a_usage_error_that_installs_nothing(self):
        from korapy import hubcli
        from korapy import settings as settings_module

        with (
            mock.patch.object(
                settings_module,
                "load",
                return_value=heartbeat_values(**{"hub.host_id": ""}),
            ),
            mock.patch.object(hubcli, "install_heartbeat_timer") as installed,
        ):
            self.assertEqual(hubcli.cmd_install_heartbeat_timer(argparse.Namespace()), 4)
        installed.assert_not_called()

    def test_install_with_a_bad_gap_is_a_usage_error_that_installs_nothing(self):
        import io
        from contextlib import redirect_stderr

        from korapy import hubcli
        from korapy import settings as settings_module

        with (
            mock.patch.object(
                settings_module,
                "load",
                return_value=heartbeat_values(**{"hub.heartbeat_s": 0}),
            ),
            mock.patch.object(hubcli, "install_heartbeat_timer") as installed,
        ):
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(hubcli.cmd_install_heartbeat_timer(argparse.Namespace()), 4)
            self.assertIn("hub.heartbeat_s", err.getvalue())
        installed.assert_not_called()

    def test_install_maps_install_failures_to_their_exit_codes(self):
        from korapy import drive, hubcli
        from korapy import settings as settings_module
        from korapy import units

        for error, code in (
            (drive.TimerError("nope"), 4),
            (units.Unreachable("no bus"), 3),
        ):
            with self.subTest(code=code):
                with (
                    mock.patch.object(settings_module, "load", return_value=heartbeat_values()),
                    mock.patch.object(hubcli, "install_heartbeat_timer", side_effect=error),
                ):
                    self.assertEqual(hubcli.cmd_install_heartbeat_timer(argparse.Namespace()), code)

    def test_install_with_unreadable_settings_is_a_usage_error(self):
        from korapy import hubcli
        from korapy import settings as settings_module

        with (
            mock.patch.object(
                settings_module,
                "load",
                side_effect=settings_module.SettingsError("broken"),
            ),
            mock.patch.object(hubcli, "install_heartbeat_timer") as installed,
        ):
            self.assertEqual(hubcli.cmd_install_heartbeat_timer(argparse.Namespace()), 4)
        installed.assert_not_called()


class HeartbeatDaemonContractTest(unittest.TestCase):
    def parse(self, *argv):
        from korapy import cli

        return cli.build_parser().parse_args(["hub", "heartbeat", *argv])

    def test_daemon_retries_a_down_hub_instead_of_exiting_3(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        sleeps = []

        def sleep_then_stop(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 1:
                raise KeyboardInterrupt

        with (
            mock.patch.object(hubcli, "_beat_once", side_effect=[3, 0]) as beat,
            mock.patch.object(hubcli.time, "sleep", side_effect=sleep_then_stop),
        ):
            code, _ = run_verb(self.parse(), fake_hub, store)
        self.assertEqual(code, 0)
        self.assertEqual(beat.call_count, 2)
        self.assertEqual(sleeps, [30, 30])

    def test_daemon_exits_4_when_a_later_beat_refuses_config(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        sleeps = []

        with (
            mock.patch.object(hubcli, "_beat_once", side_effect=[0, 4]) as beat,
            mock.patch.object(
                hubcli.time, "sleep", side_effect=lambda seconds: sleeps.append(seconds)
            ),
        ):
            code, _ = run_verb(self.parse(), fake_hub, store)
        self.assertEqual(code, 4)
        self.assertEqual(beat.call_count, 2)
        self.assertEqual(sleeps, [30])

    def test_daemon_exits_zero_when_the_sleep_is_interrupted(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()

        def sleep_once(seconds):
            raise KeyboardInterrupt

        with (
            mock.patch.object(hubcli, "_beat_once", return_value=0),
            mock.patch.object(hubcli.time, "sleep", side_effect=sleep_once),
        ):
            code, _ = run_verb(self.parse(), fake_hub, store)
        self.assertEqual(code, 0)

    def test_sigterm_stops_the_daemon_with_exit_zero(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        seen = {}

        real_signal = signal.signal

        def spy(sig, handler):
            seen[sig] = handler
            return real_signal(sig, handler)

        def sleep_once(seconds):
            raise seen[signal.SIGTERM](signal.SIGTERM, None)

        class Stop(Exception):
            pass

        with (
            mock.patch.object(hubcli.time, "sleep", side_effect=sleep_once),
            mock.patch.object(signal, "signal", side_effect=spy),
        ):
            with self.assertRaises(SystemExit) as caught:
                run_verb(self.parse(), fake_hub, store)
        self.assertEqual(caught.exception.code, 0)
        self.assertIn(signal.SIGTERM, seen)

    def test_once_installs_no_signal_handler(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()

        with mock.patch.object(signal, "signal") as installed:
            code, _ = run_verb(self.parse("--once"), fake_hub, store)
        self.assertEqual(code, 0)
        installed.assert_not_called()

    def test_sigterm_disposition_is_restored_after_the_daemon(self):
        from korapy import hubcli
        from tests.test_drive_hub import FakeHub

        tmp, store, _ = stored_board()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(store.close)
        fake_hub = FakeHub()
        before = signal.getsignal(signal.SIGTERM)

        def sleep_once(seconds):
            raise KeyboardInterrupt

        with (
            mock.patch.object(hubcli, "_beat_once", return_value=0),
            mock.patch.object(hubcli.time, "sleep", side_effect=sleep_once),
        ):
            code, _ = run_verb(self.parse(), fake_hub, store)
        self.assertEqual(code, 0)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
