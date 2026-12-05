"""The TUI spawns at most one subprocess binary (docs/20, section 6 rule 10).

`y` inside tmux pipes the shown URL into ``tmux load-buffer -w -``
(a ``load-buffer`` success then reads ``tmux show-options -gv
set-clipboard``); ``tmux`` is the one subprocess binary the TUI
runs. This test scans ``tui/src`` for process spawns and pins the
allowlist: exactly ``tmux`` with exactly those two argv forms,
argv only (never a shell string), with the child's stdin closed
and its exit read on a bounded wait. It also pins the doc
freshness the ticket requires: the design names the exception,
and the TUI README names how copying works with the two tmux
settings that matter. Reading the tree touches nothing outside
it.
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
    """`tmux load-buffer` is the one subprocess, and nothing else."""

    def test_only_tmux_load_buffer_spawns(self):
        # The seam takes its program as a parameter (so the
        # deadline test can pass a non-reading stand-in), which a
        # literal-binary scan cannot see: pin the one `Command`
        # site and prove both call sites pass the tmux literal.
        for path in rust_sources():
            text = path.read_text(encoding="utf-8")
            if path.name == "clipboard.rs":
                self.assertEqual(
                    text.count("Command::new("),
                    1,
                    "the clipboard seam spawns behind exactly one site",
                )
                self.assertIn(
                    "Command::new(program)",
                    text,
                    "the one site runs its program parameter, argv only",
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
        # already counts exactly one site; this test proves the
        # seam itself is private and only ever fed the tmux
        # literal, so the parameter cannot carry another binary.
        text = (SRC / "clipboard.rs").read_text(encoding="utf-8")
        stripped = text.replace("Command::new(program)", "ALLOWLISTED_SPAWN", 1)
        self.assertNotIn(
            "Command::new(",
            stripped,
            "clipboard.rs builds no other command: a dynamic binary would evade the parameter pin",
        )
        self.assertNotIn(
            "pub fn run_tmux(",
            text,
            "the seam runner stays private: only the two tmux-fed wrappers reach it",
        )

    def test_no_other_spawn_api_reaches_a_process(self):
        for path in rust_sources():
            text = path.read_text(encoding="utf-8")
            if path.name == "clipboard.rs":
                # The one allowed spawn, already pinned to its
                # program parameter and argv above, leaves the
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
