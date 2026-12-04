//! The clipboard path: the one `copy_to_clipboard` every copy uses.
//!
//! `y` copies the shown ticket URL. Inside tmux (`$TMUX` set) the
//! text rides `tmux load-buffer -w -` on stdin first: tmux then
//! owns the clipboard write, which works with the stock
//! `allow-passthrough off` plus `set-clipboard` set on tmux 3.2 or
//! newer (the `-w` flag needs 3.2). The child's stdin is closed
//! and its exit read on a bounded wait, so a missing, old or
//! wedged tmux fails the route instead of blocking the TUI. When that fails the plain OSC 52
//! sequence goes to the terminal, and when that fails the same
//! sequence wrapped in tmux's DCS passthrough goes out (which
//! needs `allow-passthrough on`). Outside tmux only the plain
//! OSC 52 sequence goes out. The command runners arrive injected
//! so tests never run a real `tmux` or write to the real
//! terminal; `main` passes the real ones.

use std::io;

/// The largest payload `y` copies: anything over 100 KB is refused
/// with a message and nothing is spawned or written.
pub const COPY_MAX_BYTES: usize = 100 * 1024;

/// How one copy went: the status line names it in a word from
/// `words`, so a copy never reads as silent.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CopyOutcome {
    /// `tmux load-buffer -w -` owned the write.
    ViaTmux,
    /// A terminal sequence owned it: the plain OSC 52 one, or the
    /// DCS-wrapped one inside tmux.
    ViaTerminal,
    /// Nothing was copied; the status line carries the reason.
    Failed(CopyReason),
}

/// Why a copy copied nothing.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CopyReason {
    /// The payload is over [`COPY_MAX_BYTES`].
    TooLarge,
    /// The payload carries an ESC byte or control characters.
    Unsafe,
    /// Inside tmux every route failed: the likely cause is a tmux
    /// older than 3.2, which does not know the `-w` flag.
    TmuxTooOld,
    /// Outside tmux the OSC 52 write failed.
    NoRoute,
}

/// Whether `text` may ride the clipboard routes: exactly the shown
/// URL (no ESC byte, no control characters) within the bound.
/// Pure: refusals happen before anything is spawned or written.
pub fn validate_copy_payload(text: &str) -> Result<(), CopyReason> {
    if text.len() > COPY_MAX_BYTES {
        return Err(CopyReason::TooLarge);
    }
    if text.bytes().any(|byte| byte < 0x20 || byte == 0x7f) {
        return Err(CopyReason::Unsafe);
    }
    Ok(())
}

/// The plain OSC 52 clipboard-write sequence for `text`. Pure.
pub fn plain_sequence(text: &str) -> String {
    crate::terminal::osc52_copy(text)
}

/// The OSC 52 sequence wrapped in tmux's DCS passthrough: `ESC
/// Ptmux ; <sequence with every ESC doubled> ESC \`. Needs
/// `allow-passthrough on`. Pure.
pub fn wrapped_sequence(text: &str) -> String {
    let inner = plain_sequence(text).replace('\x1b', "\x1b\x1b");
    format!("\x1bPtmux;{inner}\x1b\\")
}

/// Copy `text` through the winning route and report how it went.
///
/// When `in_tmux` holds, the text goes to `run_tmux` first (the
/// real one pipes it into `tmux load-buffer -w -` on stdin), then
/// the plain OSC 52 sequence to `write_terminal`, then the
/// DCS-wrapped one. Otherwise only the plain OSC 52 sequence goes
/// to `write_terminal`. An invalid payload copies nothing and the
/// runners stay untouched, so nothing is ever spawned or written
/// for it. Pure over the injected runners: tests pass fakes.
pub fn copy_to_clipboard(
    text: &str,
    in_tmux: bool,
    run_tmux: &dyn Fn(&str) -> io::Result<()>,
    write_terminal: &dyn Fn(&[u8]) -> io::Result<()>,
) -> CopyOutcome {
    if let Err(reason) = validate_copy_payload(text) {
        return CopyOutcome::Failed(reason);
    }
    if in_tmux {
        if run_tmux(text).is_ok() {
            return CopyOutcome::ViaTmux;
        }
        if write_terminal(plain_sequence(text).as_bytes()).is_ok() {
            return CopyOutcome::ViaTerminal;
        }
        if write_terminal(wrapped_sequence(text).as_bytes()).is_ok() {
            return CopyOutcome::ViaTerminal;
        }
        return CopyOutcome::Failed(CopyReason::TmuxTooOld);
    }
    if write_terminal(plain_sequence(text).as_bytes()).is_ok() {
        return CopyOutcome::ViaTerminal;
    }
    CopyOutcome::Failed(CopyReason::NoRoute)
}

/// How long the clipboard seam waits for `tmux load-buffer` to
/// exit before giving up on it: a wedged server must fail the
/// route, never stall the event loop.
pub const TMUX_WAIT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(2);

/// The one subprocess the TUI runs: pipe `text` into
/// `tmux load-buffer -w -` on stdin. Argv only, never a shell
/// string; tmux then owns the clipboard write. The child's stdin
/// is closed and its exit read on a bounded wait, so a missing
/// tmux (spawn error), an old one (a nonzero exit for the unknown
/// `-w` flag) or a wedged server (no exit before the timeout,
/// killed and reaped) fails the route instead of blocking the
/// TUI. `main` passes this as the `run_tmux` runner; tests inject
/// fakes instead.
pub fn run_tmux_load_buffer(text: &str) -> io::Result<()> {
    use std::io::Write;
    use std::process::{Command, Stdio};
    let mut child = Command::new("tmux")
        .args(["load-buffer", "-w", "-"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()?;
    let wrote = match child.stdin.take() {
        Some(mut stdin) => stdin.write_all(text.as_bytes()).is_ok(),
        None => false,
    };
    let deadline = std::time::Instant::now() + TMUX_WAIT_TIMEOUT;
    loop {
        match child.try_wait()? {
            Some(status) => {
                if wrote && status.success() {
                    return Ok(());
                }
                return Err(io::Error::other("tmux load-buffer refused the copy"));
            }
            None => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(io::Error::other("tmux load-buffer timed out"));
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
        }
    }
}

/// Write one clipboard sequence to the terminal the loop draws
/// on. `main` passes this as the `write_terminal` runner; tests
/// inject fakes instead.
pub fn write_terminal_bytes(bytes: &[u8]) -> io::Result<()> {
    use std::io::Write;
    let mut stdout = std::io::stdout();
    stdout.write_all(bytes)?;
    stdout.flush()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::rc::Rc;

    /// A fake runner pair recording which route ran and answering
    /// scripted results, so the matrix below never spawns or
    /// writes.
    struct Fakes {
        tmux_calls: Rc<Cell<usize>>,
        terminal_calls: Rc<Cell<usize>>,
        tmux_ok: bool,
        plain_ok: bool,
        wrapped_ok: bool,
    }

    impl Fakes {
        fn succeeding() -> Self {
            Fakes {
                tmux_calls: Rc::new(Cell::new(0)),
                terminal_calls: Rc::new(Cell::new(0)),
                tmux_ok: true,
                plain_ok: true,
                wrapped_ok: true,
            }
        }

        fn run_tmux(&self) -> impl Fn(&str) -> io::Result<()> + '_ {
            let calls = Rc::clone(&self.tmux_calls);
            let ok = self.tmux_ok;
            move |_| {
                calls.set(calls.get() + 1);
                if ok {
                    Ok(())
                } else {
                    Err(io::Error::other("tmux refused the copy"))
                }
            }
        }

        /// The terminal fake fails the plain sequence and the
        /// wrapped one independently, matching the two writes the
        /// route performs in order.
        fn write_terminal(&self) -> impl Fn(&[u8]) -> io::Result<()> + '_ {
            let calls = Rc::clone(&self.terminal_calls);
            let plain_ok = self.plain_ok;
            let wrapped_ok = self.wrapped_ok;
            move |bytes| {
                let attempt = calls.get();
                calls.set(attempt + 1);
                let wrapped = bytes.starts_with(b"\x1bPtmux;");
                let ok = if wrapped { wrapped_ok } else { plain_ok };
                if ok {
                    Ok(())
                } else {
                    Err(io::Error::other("the terminal refused the copy"))
                }
            }
        }

        fn copy(&self, text: &str, in_tmux: bool) -> CopyOutcome {
            copy_to_clipboard(text, in_tmux, &self.run_tmux(), &self.write_terminal())
        }
    }

    #[test]
    fn payloads_over_100_kb_are_refused_before_any_route_runs() {
        let fakes = Fakes::succeeding();
        let big = "u".repeat(COPY_MAX_BYTES + 1);
        assert_eq!(
            fakes.copy(&big, true),
            CopyOutcome::Failed(CopyReason::TooLarge),
            "over 100 KB copies nothing"
        );
        assert_eq!(
            fakes.copy(&big, false),
            CopyOutcome::Failed(CopyReason::TooLarge),
            "the bound holds outside tmux too"
        );
        assert_eq!(
            fakes.tmux_calls.get(),
            0,
            "no spawn for an oversized payload"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            0,
            "no write for an oversized payload"
        );
        assert_eq!(
            fakes.copy(&"u".repeat(COPY_MAX_BYTES), true),
            CopyOutcome::ViaTmux,
            "exactly 100 KB still copies"
        );
    }

    #[test]
    fn escape_and_control_bytes_are_refused_before_any_route_runs() {
        let fakes = Fakes::succeeding();
        for payload in [
            "https://example.com/\x1b[2J",
            "https://example.com/\n",
            "https://example.com/\t",
            "https://example.com/\x7f",
        ] {
            assert_eq!(
                fakes.copy(payload, true),
                CopyOutcome::Failed(CopyReason::Unsafe),
                "no ESC byte or control character rides the clipboard, got {payload:?}"
            );
        }
        assert_eq!(fakes.tmux_calls.get(), 0, "no spawn for an unsafe payload");
        assert_eq!(
            fakes.terminal_calls.get(),
            0,
            "no write for an unsafe payload"
        );
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTmux,
            "the shown URL copies"
        );
    }

    #[test]
    fn the_plain_sequence_is_exactly_the_osc52_write() {
        assert_eq!(
            plain_sequence("https://example.com/repo-a/38"),
            crate::terminal::osc52_copy("https://example.com/repo-a/38"),
            "the plain route is the one OSC 52 write"
        );
    }

    #[test]
    fn the_wrapped_sequence_doubles_every_escape() {
        let sequence = wrapped_sequence("https://example.com/repo-a/38");
        assert!(
            sequence.starts_with("\x1bPtmux;"),
            "the wrap opens the tmux passthrough, got {sequence:?}"
        );
        assert!(
            sequence.ends_with("\x1b\\"),
            "the wrap closes with ST, got {sequence:?}"
        );
        let inner = &sequence["\x1bPtmux;".len()..sequence.len() - "\x1b\\".len()];
        assert_eq!(
            inner,
            plain_sequence("https://example.com/repo-a/38").replace('\x1b', "\x1b\x1b"),
            "every ESC inside the passthrough is doubled"
        );
        assert!(
            !inner.contains('\x1b') || inner.contains("\x1b\x1b"),
            "no lone ESC rides the passthrough, got {inner:?}"
        );
    }

    #[test]
    fn outside_tmux_only_the_plain_sequence_runs() {
        let fakes = Fakes::succeeding();
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", false),
            CopyOutcome::ViaTerminal
        );
        assert_eq!(fakes.tmux_calls.get(), 0, "no tmux spawn outside tmux");
        assert_eq!(fakes.terminal_calls.get(), 1, "one terminal write");

        let mut fakes = Fakes::succeeding();
        fakes.plain_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", false),
            CopyOutcome::Failed(CopyReason::NoRoute),
            "a refused OSC 52 write outside tmux names the missing route"
        );
        assert_eq!(fakes.tmux_calls.get(), 0, "no tmux spawn on the way down");
        assert_eq!(
            fakes.terminal_calls.get(),
            1,
            "no wrapped write outside tmux: plain OSC 52 only"
        );
    }

    #[test]
    fn inside_tmux_load_buffer_wins_and_stops_the_fallthrough() {
        let fakes = Fakes::succeeding();
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTmux
        );
        assert_eq!(fakes.tmux_calls.get(), 1, "the tmux route runs first");
        assert_eq!(
            fakes.terminal_calls.get(),
            0,
            "no terminal write once tmux owns the copy"
        );
    }

    #[test]
    fn inside_tmux_a_failed_load_buffer_falls_through_to_plain_osc52() {
        let mut fakes = Fakes::succeeding();
        fakes.tmux_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTerminal
        );
        assert_eq!(fakes.tmux_calls.get(), 1, "the tmux route runs first");
        assert_eq!(fakes.terminal_calls.get(), 1, "then the plain sequence");
    }

    #[test]
    fn inside_tmux_a_failed_plain_write_falls_through_to_the_wrap() {
        let mut fakes = Fakes::succeeding();
        fakes.tmux_ok = false;
        fakes.plain_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTerminal,
            "the DCS wrap still lands through the terminal"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            2,
            "plain first, then the wrapped sequence"
        );
    }

    #[test]
    fn inside_tmux_every_failed_route_names_the_old_tmux() {
        let mut fakes = Fakes::succeeding();
        fakes.tmux_ok = false;
        fakes.plain_ok = false;
        fakes.wrapped_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::Failed(CopyReason::TmuxTooOld),
            "total failure inside tmux names the old tmux"
        );
        assert_eq!(fakes.tmux_calls.get(), 1, "the tmux route ran");
        assert_eq!(fakes.terminal_calls.get(), 2, "both terminal writes ran");
    }

    #[test]
    fn the_tmux_runner_gets_the_text_not_a_shell_string() {
        let seen: Rc<Cell<Option<String>>> = Rc::new(Cell::new(None));
        let seen_each = Rc::clone(&seen);
        let run_tmux = move |text: &str| {
            seen_each.set(Some(text.to_string()));
            Ok(())
        };
        let write_terminal = |_: &[u8]| -> io::Result<()> {
            panic!("the tmux route wins, so no terminal write runs");
        };
        assert_eq!(
            copy_to_clipboard(
                "https://example.com/repo-a/38",
                true,
                &run_tmux,
                &write_terminal
            ),
            CopyOutcome::ViaTmux
        );
        assert_eq!(
            seen.take().as_deref(),
            Some("https://example.com/repo-a/38"),
            "the runner receives the payload to pipe on stdin, never a shell string"
        );
    }
}
