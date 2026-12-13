"""`korapy serve install-unit`: unit text, install, reinstall and uninstall.

Everything runs against fakes at the single seams: a fake `run` for the
`systemctl` calls and a temporary `XDG_CONFIG_HOME` for the unit file,
so no test touches the manager, the network or the real home.
"""

import inspect
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from korapy import cli, drivestate, serve, units


def proc(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(["systemctl"], returncode, stdout, stderr)


def home_env():
    """An env mapping whose systemd user dir is a fresh temp dir."""
    tmp = tempfile.mkdtemp(prefix="korapy-serve-home-")
    return {"XDG_CONFIG_HOME": os.path.join(tmp, "config")}


GOLDEN = (
    "[Unit]\n"
    "Description=korapy dashboard API (read-only, loopback)\n"
    "\n"
    "[Service]\n"
    "Type=simple\n"
    "ExecStart=%h/.local/bin/korapy serve --bind 127.0.0.1 --port 8420\n"
    "Restart=always\n"
    "RestartSec=5\n"
    "Environment=PATH=%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n"
    "\n"
    "[Install]\n"
    "WantedBy=default.target\n"
)


class UnitText(unittest.TestCase):
    def test_the_rendered_unit_is_pinned(self):
        self.assertEqual(
            serve.serve_unit_text("127.0.0.1", 8420, korapy_bin="%h/.local/bin/korapy"),
            GOLDEN,
        )

    def test_the_shipped_unit_runs_the_dashboard_on_loopback(self):
        self.assertIn("korapy serve --bind 127.0.0.1 --port 8420", GOLDEN)

    def test_the_unit_restarts_always_with_a_short_delay(self):
        self.assertIn("Restart=always", GOLDEN)
        self.assertIn(f"RestartSec={serve.SERVE_RESTART_SEC}", GOLDEN)
        self.assertLessEqual(serve.SERVE_RESTART_SEC, 30)

    def test_the_unit_path_includes_the_user_local_bin(self):
        self.assertIn("Environment=PATH=%h/.local/bin:", GOLDEN)

    def test_the_unit_is_wanted_by_the_default_target(self):
        self.assertIn("WantedBy=default.target", GOLDEN)

    def test_the_unit_uses_only_specifiers_never_a_home_path(self):
        text = serve.serve_unit_text("127.0.0.1", 8420)
        self.assertIn("%h", text)
        self.assertNotIn("$HOME", text)
        self.assertNotIn(os.path.expanduser("~"), text)

    def test_the_default_binary_is_the_shipped_make_install_location(self):
        from korapy import drive

        text = serve.serve_unit_text("127.0.0.1", 8420)
        self.assertIn(f"ExecStart={drive.TIMER_KORAPY_BIN} serve", text)

    def test_the_binary_fact_lives_in_one_place(self):
        from korapy import drive

        self.assertEqual(drive.TIMER_KORAPY_BIN, drivestate.TIMER_KORAPY_BIN)
        self.assertEqual(serve.serve_unit_text("127.0.0.1", 8420).count("%h"), 2)

    def test_an_explicit_binary_is_honored(self):
        text = serve.serve_unit_text("127.0.0.1", 8420, korapy_bin="/opt/fleet/bin/korapy")
        self.assertIn("ExecStart=/opt/fleet/bin/korapy serve", text)

    def test_the_unit_path_follows_an_explicit_binary(self):
        text = serve.serve_unit_text("127.0.0.1", 8420, korapy_bin="/opt/fleet/bin/korapy")
        self.assertIn("Environment=PATH=/opt/fleet/bin:", text)
        self.assertNotIn("%h", text)

    def test_a_non_loopback_bind_is_refused_like_serve_refuses_it(self):
        for bind in ("0.0.0.0", "::", "192.0.2.1"):
            with self.subTest(bind=bind):
                with self.assertRaises(serve.ServeError):
                    serve.serve_unit_text(bind, 8420)

    def test_a_bad_port_is_refused_like_serve_refuses_it(self):
        for port in (-1, 65536, "8420", None, True):
            with self.subTest(port=port):
                with self.assertRaises(serve.ServeError):
                    serve.serve_unit_text("127.0.0.1", port)

    def test_an_ephemeral_port_is_refused_for_the_unit_only(self):
        # The server itself still takes --port 0 for a throwaway run;
        # the unit cannot: Restart=always would rebake a new ephemeral
        # port on every crash, so install fails closed (exit 4).
        self.assertIsNone(serve.check_bind("127.0.0.1", 0, allow_remote=False, has_token=False))
        with self.assertRaises(serve.ServeError):
            serve.serve_unit_text("127.0.0.1", 0)


class UnitPath(unittest.TestCase):
    def test_the_unit_lives_in_the_systemd_user_dir(self):
        env = home_env()
        self.assertEqual(
            serve.serve_unit_path(env),
            os.path.join(drivestate.timer_dir(env), serve.SERVE_UNIT_NAME),
        )
        self.assertEqual(serve.SERVE_UNIT_NAME, "korapy-serve.service")

    def test_the_unit_dir_agrees_with_the_timer_dir(self):
        for env in ({}, {"XDG_CONFIG_HOME": "/x/config"}):
            with self.subTest(env=env):
                self.assertEqual(
                    os.path.dirname(serve.serve_unit_path(env)),
                    drivestate.timer_dir(env),
                )


class InstallServeUnit(unittest.TestCase):
    def test_install_writes_the_unit_then_reloads_and_enables(self):
        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        path, changed = serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
        self.assertTrue(changed)
        self.assertEqual(path, serve.serve_unit_path(env))
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), GOLDEN)
        self.assertEqual(
            seen,
            [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", serve.SERVE_UNIT_NAME],
            ],
        )

    def test_reinstall_reports_unchanged_and_still_ensures_enabled(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        first = serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
        seen = []
        second = serve.install_serve_unit(
            env=env,
            run=lambda argv, timeout: seen.append(argv) or proc(""),
            bind="127.0.0.1",
            port=8420,
        )
        self.assertEqual(first[0], second[0])
        self.assertFalse(second[1])
        self.assertEqual(
            seen,
            [["systemctl", "--user", "enable", "--now", serve.SERVE_UNIT_NAME]],
        )

    def test_a_reinstall_after_a_settings_change_rewrites_the_unit(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
        path, changed = serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8421)
        self.assertTrue(changed)
        with open(path, encoding="utf-8") as handle:
            self.assertIn("--port 8421", handle.read())

    def test_a_refused_bind_writes_nothing(self):
        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused bind must not reach systemctl")

        with self.assertRaises(serve.ServeError):
            serve.install_serve_unit(env=env, run=run, bind="0.0.0.0", port=8420)
        self.assertFalse(os.path.exists(serve.serve_unit_path(env)))

    def test_an_ephemeral_port_writes_nothing(self):
        env = home_env()

        def run(argv, timeout):
            raise AssertionError("a refused port must not reach systemctl")

        with self.assertRaises(serve.ServeError):
            serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=0)
        self.assertFalse(os.path.exists(serve.serve_unit_path(env)))

    def test_a_manager_seam_timeout_is_unreachable(self):
        def run(argv, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)

        with self.assertRaises(units.Unreachable) as ctx:
            serve.install_serve_unit(env=home_env(), run=run, bind="127.0.0.1", port=8420)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_manager_seam_os_error_is_unreachable(self):
        def run(argv, timeout):
            raise OSError("no manager on this host")

        with self.assertRaises(units.Unreachable) as ctx:
            serve.install_serve_unit(env=home_env(), run=run, bind="127.0.0.1", port=8420)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_a_reload_failure_names_the_step(self):
        def run(argv, timeout):
            if argv[-1] == "daemon-reload":
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(serve.ServeError) as ctx:
            serve.install_serve_unit(env=home_env(), run=run, bind="127.0.0.1", port=8420)
        self.assertIn("daemon-reload", str(ctx.exception))

    def test_an_enable_failure_is_a_serve_error(self):
        def run(argv, timeout):
            if argv[-1] == serve.SERVE_UNIT_NAME:
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(serve.ServeError):
            serve.install_serve_unit(env=home_env(), run=run, bind="127.0.0.1", port=8420)

    def test_an_unreachable_bus_is_exit_3(self):
        def run(argv, timeout):
            return proc("", "Failed to connect to bus: refused.", 1)

        with self.assertRaises(units.Unreachable) as ctx:
            serve.install_serve_unit(env=home_env(), run=run, bind="127.0.0.1", port=8420)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_an_absent_systemctl_is_unreachable_through_the_real_seam(self):
        empty = tempfile.mkdtemp(prefix="korapy-no-systemctl-")
        with mock.patch.dict(os.environ, {"PATH": empty}):
            with self.assertRaises(units.Unreachable) as ctx:
                serve.install_serve_unit(
                    env=home_env(),
                    run=units.default_run,
                    bind="127.0.0.1",
                    port=8420,
                )
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_an_unwritable_home_is_a_serve_error(self):
        blocked = os.path.join(tempfile.mkdtemp(prefix="korapy-serve-blocked-"), "file")
        with open(blocked, "w", encoding="utf-8") as handle:
            handle.write("in the way")
        with self.assertRaises(serve.ServeError):
            serve.install_serve_unit(
                env={"XDG_CONFIG_HOME": blocked},
                run=lambda argv, timeout: proc(""),
                bind="127.0.0.1",
                port=8420,
            )


class UninstallServeUnit(unittest.TestCase):
    def test_the_seam_is_a_required_argument(self):
        params = inspect.signature(serve.uninstall_serve_unit).parameters
        self.assertIn("run", params)
        self.assertEqual(params["run"].default, inspect.Parameter.empty)

    def test_a_missing_unit_reports_false_and_reaches_no_seam(self):
        def run(argv, timeout):
            raise AssertionError("nothing installed means no systemctl call")

        self.assertFalse(serve.uninstall_serve_unit(run=run, env=home_env()))

    def test_a_unit_removed_mid_uninstall_reports_false(self):
        env = home_env()
        seen = []

        def run(argv, timeout):
            seen.append(argv)
            return proc("")

        serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
        with mock.patch.object(
            serve.os,
            "unlink",
            side_effect=FileNotFoundError(2, "No such file or directory"),
        ):
            self.assertFalse(serve.uninstall_serve_unit(run=run, env=env))
        self.assertEqual(
            seen[-1],
            ["systemctl", "--user", "disable", "--now", serve.SERVE_UNIT_NAME],
        )

    def test_a_disable_failure_with_a_concurrently_removed_unit_reports_false(self):
        def failing_with(path, stderr):
            def failing(argv, timeout):
                os.unlink(path)
                return proc("", stderr, 1)

            return failing

        def failing_raise(path):
            def failing(argv, timeout):
                os.unlink(path)
                raise OSError("no manager on this host")

            return failing

        for label, make_failing in (
            ("serve-error", lambda path: failing_with(path, "boom")),
            (
                "unreachable-bus",
                lambda path: failing_with(path, "Failed to connect to bus: refused."),
            ),
            ("unreachable-raise", failing_raise),
        ):
            with self.subTest(label=label):
                env = home_env()

                def run(argv, timeout):
                    return proc("")

                serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
                failing = make_failing(serve.serve_unit_path(env))

                self.assertFalse(serve.uninstall_serve_unit(run=failing, env=env))

    def test_uninstall_disables_stops_removes_and_reloads(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        path, _changed = serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)
        seen = []

        def watch(argv, timeout):
            seen.append(argv)
            return proc("")

        self.assertTrue(serve.uninstall_serve_unit(run=watch, env=env))
        self.assertEqual(
            seen,
            [
                ["systemctl", "--user", "disable", "--now", serve.SERVE_UNIT_NAME],
                ["systemctl", "--user", "daemon-reload"],
            ],
        )
        self.assertFalse(os.path.exists(path))

    def test_a_disable_failure_is_a_serve_error(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)

        def failing(argv, timeout):
            if argv[2] == "disable":
                return proc("", "boom", 1)
            return proc("")

        with self.assertRaises(serve.ServeError):
            serve.uninstall_serve_unit(run=failing, env=env)

    def test_an_unreachable_bus_is_exit_3(self):
        env = home_env()

        def run(argv, timeout):
            return proc("")

        serve.install_serve_unit(env=env, run=run, bind="127.0.0.1", port=8420)

        def down(argv, timeout):
            return proc("", "Failed to connect to bus: refused.", 1)

        with self.assertRaises(units.Unreachable) as ctx:
            serve.uninstall_serve_unit(run=down, env=env)
        self.assertEqual(ctx.exception.exit_code, 3)


class InstallVerb(unittest.TestCase):
    def test_the_parser_knows_install_unit_with_uninstall(self):
        args = cli.build_parser().parse_args(["serve", "install-unit"])
        self.assertEqual(args.serve_verb, "install-unit")
        self.assertFalse(args.uninstall)
        args = cli.build_parser().parse_args(["serve", "install-unit", "--uninstall"])
        self.assertTrue(args.uninstall)

    def test_a_bare_serve_still_means_the_server(self):
        args = cli.build_parser().parse_args(["serve"])
        self.assertIsNone(args.serve_verb)
        self.assertEqual(args.func, serve.cmd_serve)

    def test_install_unit_dispatches_to_its_own_command(self):
        args = cli.build_parser().parse_args(["serve", "install-unit"])
        self.assertEqual(args.func, serve.cmd_install_serve_unit)

    def test_install_reports_installed_and_enabled(self):
        import io
        from contextlib import redirect_stdout

        with (
            mock.patch.object(
                serve.settings, "load", return_value={"serve.bind": "127.0.0.1", "serve.port": 8420}
            ),
            mock.patch.object(
                serve, "install_serve_unit", return_value=("/u/korapy-serve.service", True)
            ) as installed,
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = serve.cmd_install_serve_unit(argparse_ns(uninstall=False))
        self.assertEqual(code, 0)
        installed.assert_called_once()
        _, kwargs = installed.call_args
        self.assertEqual(kwargs["bind"], "127.0.0.1")
        self.assertEqual(kwargs["port"], 8420)
        self.assertIn("installed /u/korapy-serve.service", out.getvalue())
        self.assertIn(f"enabled {serve.SERVE_UNIT_NAME}", out.getvalue())

    def test_reinstall_reports_unchanged(self):
        import io
        from contextlib import redirect_stdout

        with (
            mock.patch.object(
                serve.settings, "load", return_value={"serve.bind": "127.0.0.1", "serve.port": 8420}
            ),
            mock.patch.object(
                serve, "install_serve_unit", return_value=("/u/korapy-serve.service", False)
            ),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = serve.cmd_install_serve_unit(argparse_ns(uninstall=False))
        self.assertEqual(code, 0)
        self.assertIn("unchanged /u/korapy-serve.service", out.getvalue())

    def test_uninstall_reports_removed(self):
        import io
        from contextlib import redirect_stdout

        with mock.patch.object(serve, "uninstall_serve_unit", return_value=True) as removed:
            out = io.StringIO()
            with redirect_stdout(out):
                code = serve.cmd_install_serve_unit(argparse_ns(uninstall=True))
        self.assertEqual(code, 0)
        removed.assert_called_once()
        self.assertIn(f"disabled {serve.SERVE_UNIT_NAME}", out.getvalue())

    def test_uninstall_of_a_missing_unit_is_exit_1(self):
        with mock.patch.object(serve, "uninstall_serve_unit", return_value=False):
            code = serve.cmd_install_serve_unit(argparse_ns(uninstall=True))
        self.assertEqual(code, 1)

    def test_a_non_loopback_setting_is_exit_4_before_any_write(self):
        with mock.patch.object(
            serve.settings, "load", return_value={"serve.bind": "0.0.0.0", "serve.port": 8420}
        ):
            with mock.patch.object(serve, "install_serve_unit") as installed:
                installed.side_effect = serve.ServeError("refused")
                code = serve.cmd_install_serve_unit(argparse_ns(uninstall=False))
        self.assertEqual(code, 4)

    def test_an_unreachable_bus_is_exit_3(self):
        with mock.patch.object(
            serve.settings, "load", return_value={"serve.bind": "127.0.0.1", "serve.port": 8420}
        ):
            with mock.patch.object(serve, "install_serve_unit") as installed:
                installed.side_effect = units.Unreachable("down")
                code = serve.cmd_install_serve_unit(argparse_ns(uninstall=False))
        self.assertEqual(code, 3)

    def test_a_bad_setting_is_exit_4(self):
        with mock.patch.object(
            serve.settings, "load", side_effect=serve.settings.SettingsError("bad")
        ):
            code = serve.cmd_install_serve_unit(argparse_ns(uninstall=False))
        self.assertEqual(code, 4)


def argparse_ns(**kwargs):
    import argparse

    return argparse.Namespace(**kwargs)


class MakeInstall(unittest.TestCase):
    def test_make_install_runs_no_systemd_change_on_its_own(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "Makefile"), encoding="utf-8") as handle:
            lines = handle.read().splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("install:"))
        recipe = []
        for line in lines[start + 1 :]:
            if line.startswith("\t"):
                recipe.append(line)
            elif line and not line.startswith("#"):
                break
        self.assertTrue(recipe)
        for line in recipe:
            self.assertNotIn("systemctl", line)
            self.assertNotIn("systemd", line)


if __name__ == "__main__":
    unittest.main()
