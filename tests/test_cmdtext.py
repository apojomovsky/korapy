"""Command lines in messages: environment names show, values never do.

Every value here is a fake the test sets itself. A failed assertion prints
its operands, so no test may use a real environment.
"""

import argparse
import contextlib
import io
import pathlib
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from korapy import (
    accounts,
    cmdtext,
    dashboardapi,
    doctor,
    drive,
    gitrun,
    heavy,
    heavycli,
    mergesetup,
    push,
    registry,
    resources,
    takeoff,
    units,
)
from korapy.github import gh, transport

FAKE = "fake-value"
ROOT = pathlib.Path(__file__).resolve().parents[1]


class RedactTest(unittest.TestCase):
    def test_each_spelling_keeps_the_name_and_hides_the_value(self):
        for argv, shown in (
            (["systemd-run", "--setenv=K=" + FAKE], "systemd-run --setenv=K=<redacted>"),
            (["systemd-run", "--setenv", "K=" + FAKE], "systemd-run --setenv K=<redacted>"),
            (["systemd-run", "--seten=K=" + FAKE], "systemd-run --seten=K=<redacted>"),
            (["systemd-run", "-E", "K=" + FAKE], "systemd-run -E K=<redacted>"),
            (["systemd-run", "-EK=" + FAKE], "systemd-run -EK=<redacted>"),
            (["docker", "run", "-e", "K=" + FAKE], "docker run -e K=<redacted>"),
            (["docker", "run", "--env=K=" + FAKE], "docker run --env=K=<redacted>"),
            (["docker", "run", "--env", "K=" + FAKE], "docker run --env K=<redacted>"),
            (
                ["systemd-run", f"--property=Environment=K={FAKE} L={FAKE}"],
                "systemd-run --property=Environment=K=<redacted>",
            ),
            (
                ["systemd-run", "-p", "Environment=K=" + FAKE],
                "systemd-run -p Environment=K=<redacted>",
            ),
            (["env", "K=" + FAKE, "L=" + FAKE, "make"], "env K=<redacted> L=<redacted> make"),
            (["/usr/bin/env", "-i", "K=" + FAKE, "make"], "/usr/bin/env -i K=<redacted> make"),
            (["env", "-u", "X", "K=" + FAKE, "make"], "env -u X K=<redacted> make"),
            (["env", "-S", f"K={FAKE} make"], "env -S <redacted>"),
            (["env", f"-SK={FAKE} make"], "env -S<redacted>"),
            (["K=" + FAKE, "make"], "K=<redacted> make"),
        ):
            with self.subTest(shown=shown):
                self.assertEqual(cmdtext.render(argv), shown)

    def test_a_value_holding_an_equals_sign_or_a_newline_is_hidden_whole(self):
        argv = ["systemd-run", f"--setenv=K=a={FAKE}\n{FAKE}", "omp"]
        self.assertEqual(cmdtext.render(argv), "systemd-run --setenv=K=<redacted> omp")

    def test_words_that_carry_no_environment_stay(self):
        argv = ["systemd-run", "--unit=u-1", "--setenv=K", "-E", "K", "make", "TEST=1", "a=b"]
        self.assertEqual(cmdtext.redact(argv), argv)

    def test_the_command_itself_is_not_changed(self):
        argv = ["systemd-run", "--setenv=K=" + FAKE]
        cmdtext.render(argv)
        self.assertEqual(argv, ["systemd-run", "--setenv=K=" + FAKE])

    def test_a_shown_command_is_one_printable_line(self):
        shown = cmdtext.render(["omp", "one\ntwo\x1b[0m\udcff", "café"])
        self.assertEqual(shown, "omp one\\ntwo\\x1b[0m\\udcff café")

    def test_a_command_string_is_read_as_a_shell_reads_it(self):
        self.assertEqual(cmdtext.render(f"K='{FAKE} x' make"), "K=<redacted> make")
        self.assertEqual(cmdtext.render(f"K='{FAKE}"), "<unreadable command>")


class ErrorTextTest(unittest.TestCase):
    ARGV = ["systemd-run", "--setenv=K=" + FAKE, "omp"]

    def test_a_timeout_says_so_without_the_value(self):
        self.assertEqual(
            cmdtext.error_text(subprocess.TimeoutExpired(self.ARGV, 60)),
            "Command 'systemd-run --setenv=K=<redacted> omp' timed out after 60 seconds",
        )

    def test_a_failed_command_says_so_without_the_value(self):
        self.assertEqual(
            cmdtext.error_text(subprocess.CalledProcessError(5, self.ARGV)),
            "Command 'systemd-run --setenv=K=<redacted> omp' returned non-zero exit status 5",
        )

    def test_any_other_error_keeps_its_text(self):
        self.assertEqual(cmdtext.error_text(OSError("no manager")), "no manager")


class PrinterTest(unittest.TestCase):
    """Seams that never pass an environment today, but quote a command."""

    ARGV = ["git", "--setenv=FAKE_NAME=" + FAKE]

    def error(self):
        return subprocess.CalledProcessError(5, self.ARGV)

    def assert_shown(self, text):
        self.assertIn("FAKE_NAME", text)
        self.assertNotIn(FAKE, text)

    def test_the_push_seam(self):
        with mock.patch.object(gitrun, "run", side_effect=self.error()):
            self.assert_shown(push.default_run(self.ARGV).stderr)

    def test_the_git_seam(self):
        def git(args, cwd):
            raise self.error()

        with self.assertRaises(gitrun.GitError) as caught:
            gitrun.attempt(git, [], None, "cannot read")
        self.assert_shown(str(caught.exception))

    def test_the_status_and_linger_probes(self):
        run = mock.Mock(side_effect=self.error())
        self.assert_shown(dashboardapi.unit_state_for(run))
        self.assert_shown(doctor._check_linger("someone", run).detail)

    def test_the_takeoff_rows(self):
        expired = subprocess.TimeoutExpired(self.ARGV, 30)
        _, row, _ = takeoff._check_base("main", "/w", mock.Mock(side_effect=expired))
        self.assert_shown(row.detail)
        run_cmd = mock.Mock(side_effect=self.error())
        row = takeoff._check_commands(["make"], "", False, "/w", run_cmd, 30)
        self.assert_shown(row.detail)

    def test_the_merge_setup(self):
        found = subprocess.CompletedProcess([], 0, "/w\n", "")
        for answers in ([self.error()], [found, self.error()]):
            git = mock.Mock(side_effect=answers)
            with self.subTest(calls=len(answers)):
                with self.assertRaises(mergesetup.SetupError) as caught:
                    mergesetup.setup_repo("/w", git=git, available_fn=lambda: False)
                self.assert_shown(str(caught.exception))

    def test_the_command_an_agent_is_busy_with(self):
        # A heavy command started by an agent is a `systemd-run` in its tree.
        procs = [{"argv": self.ARGV, "age_s": 1.0, "pid": 7, "cpu_s": 0.0}]
        self.assert_shown(registry.busy_command(procs, 5.0)["name"])

    def test_the_lane_status(self):
        row = {"id": "1" * 32, "command": self.ARGV, "since": "x", "waited_s": 1}
        row["weight"] = {"cpu_m": 1, "memory_mb": 1}
        for part in ("holders", "waiters", "recent"):
            report = {"budget": None, "holders": [], "waiters": [], "costs": {}, "recent": []}
            report[part] = [row]
            out = io.StringIO()
            with self.subTest(part=part), contextlib.redirect_stdout(out):
                with mock.patch.multiple(
                    heavy, read_lane=mock.DEFAULT, status_report=lambda *_: report
                ):
                    heavycli.cmd_status(argparse.Namespace(json=False))
                self.assert_shown(out.getvalue())

    def test_a_refused_transport_call(self):
        with self.assertRaises(gh.GhError) as caught:
            transport._parse_args(self.ARGV)
        self.assert_shown(str(caught.exception))

    def test_a_refused_transport_word(self):
        flag = "--setenv=FAKE_NAME=" + FAKE
        for argv, why in (
            (["api", "x", flag], "unsupported flag"),
            (["api", "x", "-X", flag], "method"),
        ):
            with self.subTest(why=why), self.assertRaises(gh.GhError) as caught:
                transport._parse_args(argv)
            self.assertIn(f"{why} '--setenv=FAKE_NAME=<redacted>'", str(caught.exception))
            self.assertNotIn(FAKE.lower(), str(caught.exception).lower())

    def test_a_refused_transport_selector(self):
        with self.assertRaises(gh.GhError) as caught:
            transport._apply_jq({}, "--setenv=FAKE_NAME=" + FAKE)
        self.assert_shown(str(caught.exception))

    def test_the_systemctl_step_of_the_drive_install(self):
        for code, stderr in ((127, ""), (1, "failed to connect to bus"), (1, "refused")):
            proc = subprocess.CompletedProcess([], code, "", stderr)
            with self.subTest(code=code, stderr=stderr):
                with self.assertRaises((units.Unreachable, drive.TimerError)) as caught:
                    drive._timer_systemctl(self.ARGV[1:], run=lambda *_, **__: proc)
                self.assert_shown(str(caught.exception))

    def test_a_timed_out_heavy_command(self):
        def late(*_, **__):
            raise subprocess.TimeoutExpired(self.ARGV, 30)

        with tempfile.TemporaryDirectory() as root:
            for bypass in (None, "a reason"):
                args = argparse.Namespace(
                    command=self.ARGV,
                    timeout=None,
                    plan=False,
                    json=False,
                    bypass=bypass,
                    role="hand",
                )
                err = io.StringIO()
                with self.subTest(bypass=bypass), contextlib.redirect_stderr(err):
                    code = heavycli.cmd_run(
                        args,
                        root=root,
                        run_lane=late,
                        run_bypass=late,
                        pressure=resources.Pressure(0.0, 90.0, False),
                    )
                    self.assertEqual(code, heavycli.NO)
                    self.assertIn("timed out", err.getvalue())
                    self.assert_shown(err.getvalue())

    def test_a_reader_note(self):
        self.assert_shown(accounts.note_detail(self.error()))


class OneRendererTest(unittest.TestCase):
    """No module joins a whole command line into a message by itself."""

    JOINED = re.compile(
        r"""["'] ["']\.join\((?:.* in )?(?:\w+\[["'])?(?:argv|args|cmd|command|scope)(?:["']\])?(?: if .*)?\)"""
    )
    #: `changelog.py` runs as a standalone script, without korapy; its one
    #: command is `git` with arguments it spells itself.
    EXEMPT = {"scripts/changelog.py"}

    def test_every_printer_goes_through_cmdtext(self):
        found = []
        for top in ("src/korapy", "scripts", "tests/suiteguard.py"):
            path = ROOT / top
            for file in [path] if path.is_file() else sorted(path.rglob("*.py")):
                name = file.relative_to(ROOT).as_posix()
                if name in self.EXEMPT:
                    continue
                for number, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
                    if self.JOINED.search(line):
                        found.append(f"{name}:{number}")
        self.assertEqual(found, [], "render the command with korapy.cmdtext instead")
