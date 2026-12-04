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

#: Every ``Command::new("...")`` binary the TUI may spawn. The one
#: entry is the clipboard seam; anything else fails here.
ALLOWED_SPAWNS = {"tmux"}


def rust_sources():
    return sorted((SRC).glob("*.rs"))


def command_binaries(text):
    """Literal binaries in ``Command::new("...")`` calls."""
    return re.findall(r'Command::new\("([^"]+)"\)', text)


class TuiSpawnAllowlist(unittest.TestCase):
    """`tmux load-buffer` is the one subprocess, and nothing else."""

    def test_only_tmux_load_buffer_spawns(self):
        seen = {}
        for path in rust_sources():
            for binary in command_binaries(path.read_text(encoding="utf-8")):
                seen.setdefault(binary, []).append(path.name)
        self.assertEqual(
            set(seen),
            ALLOWED_SPAWNS,
            f"the TUI spawns {sorted(seen)} from {seen}, want only {sorted(ALLOWED_SPAWNS)}",
        )
        self.assertEqual(
            seen["tmux"],
            ["clipboard.rs"],
            f"the tmux spawn lives in the clipboard seam, not {seen['tmux']}",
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
        # The allowlist test above only sees literal binaries, so a
        # dynamic binary (Command::new(&bin), Command::new(format!(...)))
        # would pass it while spawning anything. Strip the one
        # allowed literal, pinned to exactly one site, and prove no
        # other Command::new( call remains in any file.
        text = (SRC / "clipboard.rs").read_text(encoding="utf-8")
        self.assertEqual(
            text.count('Command::new("tmux")'),
            1,
            "the one tmux spawn lives at exactly one site in the clipboard seam",
        )
        stripped = text.replace('Command::new("tmux")', "ALLOWLISTED_SPAWN", 1)
        self.assertNotIn(
            "Command::new(",
            stripped,
            "clipboard.rs builds no other command: a dynamic binary would evade the literal allowlist",
        )
        for path in rust_sources():
            if path.name == "clipboard.rs":
                continue
            self.assertNotIn(
                "Command::new(",
                path.read_text(encoding="utf-8"),
                f"{path.name} spawns no process",
            )

    def test_no_other_spawn_api_reaches_a_process(self):
        for path in rust_sources():
            text = path.read_text(encoding="utf-8")
            if path.name == "clipboard.rs":
                # The one allowed spawn, already pinned to its literal
                # and argv above, leaves the scan: anything else built
                # on process::Command still fails here.
                text = text.replace('Command::new("tmux")', "ALLOWLISTED_SPAWN", 1)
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
            "spawn_copy(tx.clone(), url.clone(), in_tmux)",
            main,
            "the `y` effect never blocks the loop: it spawns the copy",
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
            "copied through tmux",
            "sent to the terminal (not confirmed)",
            "tmux did not answer",
            "copy failed",
        ):
            self.assertIn(phrase, text, f"tui/README.md names {phrase!r}")


if __name__ == "__main__":
    unittest.main()
