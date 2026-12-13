"""The TUI spawns at most three subprocess binaries (docs/20, section 6 rule 10).

`y` inside tmux pipes the shown URL into ``tmux load-buffer -w -``
(a ``load-buffer`` success then reads ``tmux show-options -gv
set-clipboard``); the answer flow runs ``korapy answer`` with its
argv (and the ``resume`` nudge with its argv) through its own seam;
the local fleet reads through ``korapy snapshot --json`` through its
own snapshot seam, never through the dashboard API process. This
test scans ``tui/src`` for process spawns and pins the allowlist:
exactly ``tmux`` with exactly those two argv forms behind the
clipboard seam, exactly ``korapy`` behind the answer seam, and
exactly ``korapy snapshot --json`` behind the snapshot seam, each
argv only (never a shell string), with the child's stdin closed and
its exit read on a bounded wait. It also pins the doc freshness the
ticket requires: the design names the exceptions, and the TUI README
names how copying works with the two tmux settings that matter.
Reading the tree touches nothing outside it.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "tui" / "src"
DOC = ROOT / "docs" / "20-tui-dashboard.md"
README = ROOT / "tui" / "README.md"


def rust_sources():
    return sorted((SRC).glob("*.rs"))


class TuiSpawnAllowlist(unittest.TestCase):
    """`tmux load-buffer`, `korapy answer` and `korapy snapshot` are the three subprocesses, and nothing else."""

    def test_only_tmux_load_buffer_spawns(self):
        # The seam takes its program as a parameter (so the
        # deadline test can pass a non-reading stand-in), which a
        # literal-binary scan cannot see: pin the one `Command`
        # site and prove both call sites pass the tmux literal.
        for path in rust_sources():
            text = path.read_text(encoding="utf-8")
            if path.name in ("clipboard.rs", "answer_run.rs", "snapshot_run.rs"):
                self.assertEqual(
                    text.count("Command::new("),
                    1,
                    f"the {path.name} seam spawns behind exactly one site",
                )
                self.assertIn(
                    "Command::new(program)",
                    text,
                    f"the one {path.name} site runs its program parameter, argv only",
                )
            else:
                self.assertNotIn(
                    "Command::new(",
                    text,
                    f"{path.name} spawns no process",
                )
        clip = (SRC / "clipboard.rs").read_text(encoding="utf-8")
        self.assertEqual(
            clip.count('run_tmux("tmux",'),
            2,
            "both seam call sites (load-buffer, show-options) pass the tmux literal",
        )
        answer = (SRC / "answer_run.rs").read_text(encoding="utf-8")
        self.assertEqual(
            answer.count('run_korapy("korapy",'),
            2,
            "both answer seam call sites (answer, nudge) pass the korapy literal",
        )
        snapshot = (SRC / "snapshot_run.rs").read_text(encoding="utf-8")
        self.assertEqual(
            snapshot.count('run_direct_fetch_from("korapy")'),
            1,
            "the one snapshot seam call site passes the korapy literal",
        )

    def test_snapshot_argv_is_exact_and_shell_free(self):
        text = (SRC / "snapshot_run.rs").read_text(encoding="utf-8")
        self.assertIn(
            ".args(snapshot_argv())",
            text,
            "the snapshot seam runs exactly `korapy snapshot --json` through the one argv helper",
        )
        for shell in ('"sh"', '"bash"', '"-c"', "shell("):
            self.assertNotIn(
                shell,
                text,
                f"the snapshot seam never builds a shell string ({shell})",
            )

    def test_the_snapshot_child_stdin_closes_and_its_exit_is_read(self):
        # Unlike the answer seam (which pipes stdin, then takes and
        # closes it), the snapshot seam never opens stdin at all:
        # `Stdio::null()` closes it from the start.
        text = (SRC / "snapshot_run.rs").read_text(encoding="utf-8")
        for snippet in (
            "Stdio::piped()",
            ".stdin(Stdio::null())",
            ".wait()",
            "try_wait()",
            ".kill()",
        ):
            self.assertIn(
                snippet,
                text,
                f"the snapshot seam closes stdin and reads the exit on a bounded wait ({snippet})",
            )

    def test_the_fleet_poll_reads_direct_never_the_api_snapshot(self):
        main = (SRC / "main.rs").read_text(encoding="utf-8")
        self.assertIn(
            "snapshot_run",
            main,
            "the fetch worker reads the fleet through the snapshot seam",
        )
        self.assertNotIn(
            "client.snapshot",
            main,
            "the fetch worker never polls the API snapshot route for the fleet",
        )

    def test_load_buffer_argv_is_exact_and_shell_free(self):
        text = (SRC / "clipboard.rs").read_text(encoding="utf-8")
        self.assertIn(
            '"load-buffer", "-w", "-"',
            text,
            "the clipboard seam runs exactly `tmux load-buffer -w -`",
        )
        self.assertIn(
            '"show-options", "-gv", "set-clipboard"',
            text,
            "the clipboard seam reads exactly `tmux show-options -gv set-clipboard`",
        )
        for shell in ('"sh"', '"bash"', '"-c"', "shell("):
            self.assertNotIn(
                shell,
                text,
                f"the clipboard seam never builds a shell string ({shell})",
            )

    def test_the_child_stdin_closes_and_its_exit_is_read(self):
        text = (SRC / "clipboard.rs").read_text(encoding="utf-8")
        for snippet in ("Stdio::piped()", ".stdin.take()", ".wait()", "try_wait()", ".kill()"):
            self.assertIn(
                snippet,
                text,
                f"the clipboard seam closes stdin and reads the exit on a bounded wait ({snippet})",
            )

    def test_no_dynamic_spawn_hides_behind_the_allowlist(self):
        # The seam runs `Command::new(program)`, so a second
        # `Command::new(` with a smuggled binary would pass a
        # literal scan while spawning anything. The pin above
        # already counts exactly one site per seam; this test proves
        # each seam itself is private and only ever fed its own
        # literal, so the parameter cannot carry another binary.
        for name, runner, fed in (
            ("clipboard.rs", "pub fn run_tmux(", "tmux"),
            ("answer_run.rs", "pub fn run_korapy(", "korapy"),
            ("snapshot_run.rs", "pub fn run_snapshot(", "korapy"),
        ):
            text = (SRC / name).read_text(encoding="utf-8")
            stripped = text.replace("Command::new(program)", "ALLOWLISTED_SPAWN", 1)
            self.assertNotIn(
                "Command::new(",
                stripped,
                f"{name} builds no other command: a dynamic binary would evade the parameter pin",
            )
            self.assertNotIn(
                runner,
                text,
                f"the {name} seam runner stays private: only {fed}-fed wrappers reach it",
            )

    def test_no_other_spawn_api_reaches_a_process(self):
        for path in rust_sources():
            text = path.read_text(encoding="utf-8")
            if path.name in ("clipboard.rs", "answer_run.rs", "snapshot_run.rs"):
                # The allowed spawns, already pinned to their
                # program parameters and argv above, leave the
                # scan: anything else built on process::Command
                # still fails here.
                text = text.replace("Command::new(program)", "ALLOWLISTED_SPAWN", 1)
            for api in ("process::Command", "tokio::process", "popen(", "libc::system"):
                self.assertNotIn(
                    api,
                    text,
                    f"{path.name} reaches a process through {api}",
                )

    def test_y_runs_the_one_clipboard_path(self):
        main = (SRC / "main.rs").read_text(encoding="utf-8")
        self.assertEqual(
            main.count("copy_to_clipboard("),
            2,
            "the `y` effect runs the one clipboard path through the "
            "worker-thread seam and its test twin only",
        )
        self.assertIn(
            "spawn_copy(tx.clone(), url.clone(), in_tmux, copy_seq)",
            main,
            "the `y` effect never blocks the loop: it spawns the copy",
        )
        self.assertIn(
            "copy_is_current(copy_seq,",
            main,
            "a stale copy drops before the fold: only the latest `y` answers",
        )
        self.assertNotIn(
            "osc52_copy",
            main,
            "main never writes a clipboard sequence itself",
        )

    def test_the_design_names_the_exception_with_its_seam(self):
        text = DOC.read_text(encoding="utf-8")
        for phrase in (
            "tmux load-buffer -w -",
            "show-options -gv set-clipboard",
            "CopyDone",
            "tui/src/clipboard.rs",
            "set-clipboard",
            "The one exception to read-only",
        ):
            self.assertIn(phrase, text, f"docs/20 names {phrase!r}")

    def test_the_answer_seam_is_argv_only_with_a_bounded_wait(self):
        text = (SRC / "answer_run.rs").read_text(encoding="utf-8")
        for snippet in ("Stdio::null()", "try_wait()", ".kill()", ".wait()"):
            self.assertIn(
                snippet,
                text,
                f"the answer seam closes stdin and reads the exit on a bounded wait ({snippet})",
            )
        for shell in ('"sh"', '"bash"', '"-c"', "shell("):
            self.assertNotIn(
                shell,
                text,
                f"the answer seam never builds a shell string ({shell})",
            )
        self.assertIn(
            ".args(",
            text,
            "the wrappers run their argv, never a joined command",
        )

    def test_the_design_names_the_answer_exception_with_its_seam(self):
        text = DOC.read_text(encoding="utf-8")
        for phrase in (
            "korapy answer",
            "korapy resume",
            "tui/src/answer_run.rs",
            "AnswerDone",
            "NudgeDone",
            "250 ms",
            "tui-drafts",
            "0600",
            "The second exception to read-only",
        ):
            self.assertIn(phrase, text, f"docs/20 names {phrase!r}")

    def test_the_readme_names_how_copying_works(self):
        # Line-wrapped prose: collapse whitespace so a phrase split
        # over two lines still reads as one sentence.
        text = re.sub(r"\s+", " ", README.read_text(encoding="utf-8"))
        for phrase in (
            "tmux load-buffer -w -",
            "show-options -gv set-clipboard",
            "set-clipboard",
            "tmux 3.2",
            "copied ticket URL, N chars",
            "copy sent, terminal did not answer",
            "prompt row stays clear",
            "tmux is too old: needs 3.2 or newer",
            "no clipboard route",
            "tmux did not answer",
            "copy failed",
        ):
            self.assertIn(phrase, text, f"tui/README.md names {phrase!r}")


if __name__ == "__main__":
    unittest.main()
