//! The clipboard path: the one `copy_to_clipboard` every copy uses.
//!
//! `y` copies the shown ticket URL. Inside tmux (`$TMUX` set and
//! non-empty) the text rides `tmux load-buffer -w -` on stdin
//! first: tmux then owns the clipboard write, which works with the
//! stock `allow-passthrough off` plus `set-clipboard` set on tmux
//! 3.2 or newer (the `-w` flag needs 3.2). The child's stdin is
//! closed and its exit read on a bounded wait, so a missing, old
//! or wedged tmux fails the route instead of blocking the caller;
//! the caller runs the copy off the UI thread and the wait is
//! bounded (killed on expiry), so a wedged server can never stall
//! the dashboard. When the tmux route fails, the plain OSC 52
//! sequence goes to the terminal, then the same sequence wrapped
//! in tmux's DCS passthrough (which needs `allow-passthrough`
//! on). Outside tmux only the plain OSC 52 sequence goes out. A
//! terminal write is a send, never a confirmed copy: only a
//! `load-buffer` exit of 0 reads as `copied through tmux` (and a
//! server reporting `set-clipboard off` still reads as not
//! confirmed). The command runners arrive injected so tests never
//! run a real `tmux` or write to the real terminal; `main` passes
//! the real ones.

use std::io;

/// The largest payload `y` copies: anything over 100 KB is refused
/// with a message and nothing is spawned or written.
pub const COPY_MAX_BYTES: usize = 100 * 1024;

/// How one copy went: the status line names it in a word from
/// `words`, so a copy never reads as silent. Only a `load-buffer`
/// exit of 0 is a confirmed copy; every terminal write is a send.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CopyOutcome {
    /// `tmux load-buffer -w -` exited 0 and the server does not
    /// report `set-clipboard off`.
    ViaTmux,
    /// `tmux load-buffer -w -` exited 0 but the server reports
    /// `set-clipboard off`: the buffer holds the URL, yet no
    /// terminal is told, so the line says not confirmed.
    ViaTmuxClipboardOff,
    /// Outside tmux the plain OSC 52 sequence went out: sent, not
    /// confirmed.
    SentToTerminal,
    /// Inside tmux the `load-buffer` route failed for the carried
    /// reason, then the terminal sends went out (plain, then the
    /// DCS wrap): sent, not confirmed. Both steps ride the status
    /// line, so a failed tmux copy never reads as confirmed.
    TmuxFailedSentToTerminal(CopyReason),
    /// Nothing was sent; the status line carries the reason.
    Failed(CopyReason),
}

/// Why a copy copied nothing, or why a tmux route failed before
/// the terminal sends went out.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CopyReason {
    /// The payload is over [`COPY_MAX_BYTES`].
    TooLarge,
    /// The payload carries an ESC byte or control characters.
    Unsafe,
    /// The tmux route refused the copy (missing tmux, or an old
    /// one that does not know the `-w` flag): the likely cause is
    /// a tmux older than 3.2.
    TmuxTooOld,
    /// The tmux server never answered before the deadline, so the
    /// child was killed.
    TmuxNoAnswer,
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

/// Why the one tmux seam failed. The variants ride out of
/// `run_tmux` typed, never matched from a message string, so a
/// rewording or a foreign `ETIMEDOUT` can never flip the reason:
/// refused (missing tmux, or a nonzero exit for the unknown `-w`
/// flag: likely older than 3.2) or never answered before the
/// deadline (killed and reaped).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TmuxFailure {
    TooOld,
    NoAnswer,
}

/// Map a `load-buffer` failure to its reason. The seam reports a
/// killed wait with the timed-out kind; every other failure
/// (missing tmux, a nonzero exit for the unknown `-w` flag) reads
/// as an old tmux.
fn tmux_failure_reason(error: &io::Error) -> CopyReason {
    if error.kind() == io::ErrorKind::TimedOut {
        CopyReason::TmuxNoAnswer
    } else {
        CopyReason::TmuxTooOld
    }
}

/// Whether the server's `set-clipboard` reads as off: only the
/// literal `off` downgrades a `load-buffer` success to not
/// confirmed. Anything else (external, on, an empty read, a failed
/// query) keeps the confirmed copy.
fn clipboard_is_off(setting: &Result<String, io::Error>) -> bool {
    matches!(setting, Ok(value) if value.trim() == "off")
}

/// Copy `text` through the winning route and report how it went.
///
/// When `in_tmux` holds, the text goes to `run_load` first (the
/// real one pipes it into `tmux load-buffer -w -` on stdin). On
/// success `read_clipboard` (the real one asks the server for
/// `set-clipboard`) decides confirmed from off; on failure the
/// plain OSC 52 sequence goes to `write_terminal`, then the
/// DCS-wrapped one, and the outcome names both steps. Otherwise
/// only the plain OSC 52 sequence goes to `write_terminal`. A
/// write is a send, never a confirmed copy. An invalid payload
/// copies nothing and the runners stay untouched, so nothing is
/// ever spawned or written for it. Pure over the injected
/// runners: tests pass fakes.
pub fn copy_to_clipboard(
    text: &str,
    in_tmux: bool,
    run_load: &dyn Fn(&str) -> io::Result<()>,
    read_clipboard: &dyn Fn() -> io::Result<String>,
    write_terminal: &dyn Fn(&[u8]) -> io::Result<()>,
) -> CopyOutcome {
    if let Err(reason) = validate_copy_payload(text) {
        return CopyOutcome::Failed(reason);
    }
    if in_tmux {
        match run_load(text) {
            Ok(()) => {
                if clipboard_is_off(&read_clipboard()) {
                    CopyOutcome::ViaTmuxClipboardOff
                } else {
                    CopyOutcome::ViaTmux
                }
            }
            Err(error) => {
                let reason = tmux_failure_reason(&error);
                let plain_ok = write_terminal(plain_sequence(text).as_bytes()).is_ok();
                let wrapped_ok = write_terminal(wrapped_sequence(text).as_bytes()).is_ok();
                if plain_ok || wrapped_ok {
                    CopyOutcome::TmuxFailedSentToTerminal(reason)
                } else {
                    CopyOutcome::Failed(reason)
                }
            }
        }
    } else if write_terminal(plain_sequence(text).as_bytes()).is_ok() {
        CopyOutcome::SentToTerminal
    } else {
        CopyOutcome::Failed(CopyReason::NoRoute)
    }
}

/// How long the clipboard seam waits for `tmux` to exit before
/// giving up on it: a wedged server must fail the route, never
/// stall the caller. The copy itself runs off the UI thread, so
/// this bound only caps how long a `y` stays unconfirmed.
pub const TMUX_WAIT_TIMEOUT: std::time::Duration = std::time::Duration::from_millis(1500);

/// The argv forms the one seam runs: `load-buffer` owns the copy,
/// `show-options` asks whether the server forwards it. Argv only,
/// never a shell string.
const TMUX_ARGV_LOAD: &[&str] = &["load-buffer", "-w", "-"];
const TMUX_ARGV_SHOW: &[&str] = &["show-options", "-gv", "set-clipboard"];

/// The one subprocess the TUI runs, behind one spawn site: run
/// `program` with `argv`, piping `stdin_text` when one is given,
/// and return what it wrote to stdout. The child's stdin is closed
/// and its exit read on a bounded wait, so a missing tmux (a spawn
/// error), an old one (a nonzero exit for the unknown `-w` flag)
/// or a wedged server (no write and no exit before the timeout,
/// killed and reaped) fails instead of blocking. `main` reaches
/// this only through the wrappers below, always with `program`
/// `"tmux"`; tests inject fakes instead and never touch this
/// site, except the deadline test, which passes a non-reading
/// stand-in.
fn run_tmux(
    program: &str,
    argv: &[&str],
    stdin_text: Option<&str>,
) -> Result<Vec<u8>, TmuxFailure> {
    use std::io::Read;
    use std::process::{Command, Stdio};
    let mut child = Command::new(program)
        .args(argv)
        .stdin(if stdin_text.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| TmuxFailure::TooOld)?;
    // The stdin write rides its own thread under the same
    // deadline: a wedged server that never reads would otherwise
    // block `write_all` on a full pipe (past ~64 KB) forever,
    // starving the bounded `try_wait` loop below, so the loop
    // watches the writer and the child together.
    let mut writer = match (child.stdin.take(), stdin_text) {
        (Some(mut stdin), Some(text)) => {
            let owned = text.to_string();
            Some(std::thread::spawn(move || {
                use std::io::Write;
                stdin.write_all(owned.as_bytes()).is_ok()
            }))
        }
        _ => None,
    };
    let mut wrote = writer.is_none();
    let deadline = std::time::Instant::now() + TMUX_WAIT_TIMEOUT;
    loop {
        if writer.as_ref().is_some_and(|handle| handle.is_finished()) {
            wrote = writer
                .take()
                .map(|handle| handle.join().unwrap_or(false))
                .unwrap_or(false);
        }
        match child.try_wait().map_err(|_| TmuxFailure::TooOld)? {
            Some(status) => {
                // The child is gone, so its read end is closed and
                // a still-running write fails fast: join it before
                // reading the verdict.
                if let Some(handle) = writer.take() {
                    wrote = handle.join().unwrap_or(false);
                }
                let mut out = Vec::new();
                if let Some(mut stdout) = child.stdout.take() {
                    let _ = stdout.read_to_end(&mut out);
                }
                if wrote && status.success() {
                    return Ok(out);
                }
                return Err(TmuxFailure::TooOld);
            }
            None => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    // The pipe died with the child, so the writer
                    // is done: join it instead of leaking a thread
                    // per wedged copy.
                    if let Some(handle) = writer.take() {
                        let _ = handle.join();
                    }
                    return Err(TmuxFailure::NoAnswer);
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
        }
    }
}

/// Pipe `text` into `tmux load-buffer -w -` on stdin. Argv only,
/// never a shell string; tmux then owns the clipboard write.
/// `main` passes this as the `run_load` runner; tests inject
/// fakes instead.
pub fn run_tmux_load_buffer(text: &str) -> io::Result<()> {
    run_tmux("tmux", TMUX_ARGV_LOAD, Some(text))
        .map(|_| ())
        .map_err(tmux_io_error)
}

/// Ask the server for `set-clipboard` (`tmux show-options -gv
/// set-clipboard`), read only after a `load-buffer` success, so a
/// server reporting `off` still reads as not confirmed. `main`
/// passes this as the `read_clipboard` runner; tests inject fakes
/// instead.
pub fn tmux_clipboard_setting() -> io::Result<String> {
    let out = run_tmux("tmux", TMUX_ARGV_SHOW, None).map_err(tmux_io_error)?;
    String::from_utf8(out).map_err(|_| io::Error::other("tmux set-clipboard is not text"))
}

/// The runner-shaped face of a seam failure: a killed wait keeps
/// the timed-out kind, so `tmux_failure_reason` needs no message
/// string to tell it from a refusal.
fn tmux_io_error(failure: TmuxFailure) -> io::Error {
    match failure {
        TmuxFailure::TooOld => io::Error::other("tmux refused the copy"),
        TmuxFailure::NoAnswer => {
            io::Error::new(io::ErrorKind::TimedOut, "tmux load-buffer timed out")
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

    /// A fake runner set recording which route ran and answering
    /// scripted results, so the matrix below never spawns or
    /// writes.
    struct Fakes {
        load_calls: Rc<Cell<usize>>,
        setting_calls: Rc<Cell<usize>>,
        terminal_calls: Rc<Cell<usize>>,
        load_ok: bool,
        load_timeout: bool,
        setting: Result<String, ()>,
        plain_ok: bool,
        wrapped_ok: bool,
    }

    impl Fakes {
        fn succeeding() -> Self {
            Fakes {
                load_calls: Rc::new(Cell::new(0)),
                setting_calls: Rc::new(Cell::new(0)),
                terminal_calls: Rc::new(Cell::new(0)),
                load_ok: true,
                load_timeout: false,
                setting: Ok("external".to_string()),
                plain_ok: true,
                wrapped_ok: true,
            }
        }

        fn run_load(&self) -> impl Fn(&str) -> io::Result<()> + '_ {
            let calls = Rc::clone(&self.load_calls);
            let ok = self.load_ok;
            let timeout = self.load_timeout;
            move |_| {
                calls.set(calls.get() + 1);
                if ok {
                    Ok(())
                } else if timeout {
                    Err(io::Error::new(
                        io::ErrorKind::TimedOut,
                        "tmux load-buffer timed out",
                    ))
                } else {
                    Err(io::Error::other("tmux refused the copy"))
                }
            }
        }

        fn read_clipboard(&self) -> impl Fn() -> io::Result<String> + '_ {
            let calls = Rc::clone(&self.setting_calls);
            let setting = self.setting.clone();
            move || {
                calls.set(calls.get() + 1);
                setting.clone().map_err(|()| io::Error::other("no setting"))
            }
        }

        /// The terminal fake fails the plain sequence and the
        /// wrapped one independently, matching the two writes the
        /// inside-tmux route performs in order.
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
            copy_to_clipboard(
                text,
                in_tmux,
                &self.run_load(),
                &self.read_clipboard(),
                &self.write_terminal(),
            )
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
            fakes.load_calls.get(),
            0,
            "no spawn for an oversized payload"
        );
        assert_eq!(
            fakes.setting_calls.get(),
            0,
            "no setting read for an oversized payload"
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
        assert_eq!(fakes.load_calls.get(), 0, "no spawn for an unsafe payload");
        assert_eq!(
            fakes.setting_calls.get(),
            0,
            "no setting read for an unsafe payload"
        );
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
    fn outside_tmux_a_send_is_never_a_confirmed_copy() {
        let fakes = Fakes::succeeding();
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", false),
            CopyOutcome::SentToTerminal,
            "an OSC 52 write is a send, never a confirmed copy"
        );
        assert_eq!(fakes.load_calls.get(), 0, "no tmux spawn outside tmux");
        assert_eq!(fakes.setting_calls.get(), 0, "no setting read outside tmux");
        assert_eq!(fakes.terminal_calls.get(), 1, "one terminal write");

        let mut fakes = Fakes::succeeding();
        fakes.plain_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", false),
            CopyOutcome::Failed(CopyReason::NoRoute),
            "a refused OSC 52 write outside tmux names the missing route"
        );
        assert_eq!(fakes.load_calls.get(), 0, "no tmux spawn on the way down");
        assert_eq!(
            fakes.terminal_calls.get(),
            1,
            "no wrapped write outside tmux: plain OSC 52 only"
        );
    }

    #[test]
    fn inside_tmux_load_buffer_wins_and_reads_the_setting() {
        let fakes = Fakes::succeeding();
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTmux
        );
        assert_eq!(fakes.load_calls.get(), 1, "the tmux route runs first");
        assert_eq!(
            fakes.setting_calls.get(),
            1,
            "a load success reads set-clipboard"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            0,
            "no terminal write once tmux owns the copy"
        );
    }

    #[test]
    fn inside_tmux_a_failed_setting_query_keeps_the_confirmed_copy() {
        let mut fakes = Fakes::succeeding();
        fakes.setting = Err(());
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTmux,
            "only a literal off downgrades the copy"
        );
    }

    #[test]
    fn inside_tmux_set_clipboard_off_reads_as_not_confirmed() {
        let mut fakes = Fakes::succeeding();
        fakes.setting = Ok("off".to_string());
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::ViaTmuxClipboardOff,
            "a buffer nobody forwards is not a confirmed copy"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            0,
            "the buffer holds the URL, so no terminal write runs"
        );
    }

    #[test]
    fn inside_tmux_a_failed_load_buffer_sends_plain_then_wrapped() {
        let mut fakes = Fakes::succeeding();
        fakes.load_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::TmuxFailedSentToTerminal(CopyReason::TmuxTooOld),
            "a refused load-buffer names its reason beside the send"
        );
        assert_eq!(fakes.load_calls.get(), 1, "the tmux route runs first");
        assert_eq!(
            fakes.setting_calls.get(),
            0,
            "a failed load reads no setting"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            2,
            "plain first, then the wrapped sequence, both sent"
        );
    }

    #[test]
    fn inside_tmux_a_silent_server_names_no_answer_beside_the_send() {
        let mut fakes = Fakes::succeeding();
        fakes.load_ok = false;
        fakes.load_timeout = true;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::TmuxFailedSentToTerminal(CopyReason::TmuxNoAnswer),
            "a killed wait names no answer beside the send"
        );
        assert_eq!(
            fakes.terminal_calls.get(),
            2,
            "the sends still go out after a killed wait"
        );
    }

    #[test]
    fn inside_tmux_every_failed_route_names_the_tmux_reason() {
        let mut fakes = Fakes::succeeding();
        fakes.load_ok = false;
        fakes.plain_ok = false;
        fakes.wrapped_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::Failed(CopyReason::TmuxTooOld),
            "total failure inside tmux names the old tmux: nothing was sent"
        );
        assert_eq!(fakes.load_calls.get(), 1, "the tmux route ran");
        assert_eq!(fakes.terminal_calls.get(), 2, "both terminal writes ran");
    }

    #[test]
    fn inside_tmux_a_silent_server_with_no_terminal_route_names_no_answer() {
        // The missing matrix cell: a killed wait (timed-out kind)
        // plus two refused terminal writes ends in a failed copy
        // naming no answer, never an old tmux.
        let mut fakes = Fakes::succeeding();
        fakes.load_ok = false;
        fakes.load_timeout = true;
        fakes.plain_ok = false;
        fakes.wrapped_ok = false;
        assert_eq!(
            fakes.copy("https://example.com/repo-a/38", true),
            CopyOutcome::Failed(CopyReason::TmuxNoAnswer),
            "total failure after a killed wait names no answer"
        );
        assert_eq!(fakes.load_calls.get(), 1, "the tmux route ran");
        assert_eq!(
            fakes.terminal_calls.get(),
            2,
            "both terminal writes ran before failing"
        );
    }

    #[test]
    fn the_stdin_write_shares_the_wait_deadline() {
        // The review's failing case: a wedged server that never
        // reads stdin. Past the pipe buffer (~64 KB) `write_all`
        // blocks forever outside a bound, so the deadline must
        // cover the write too. `sleep` never reads and never
        // exits, so the seam must kill it and report no answer.
        let big = "u".repeat(128 * 1024);
        let started = std::time::Instant::now();
        let outcome = run_tmux("sleep", &["30"], Some(&big));
        assert_eq!(
            outcome.map(|_| ()),
            Err(TmuxFailure::NoAnswer),
            "a non-reading child fails the route at the deadline"
        );
        assert!(
            started.elapsed() < std::time::Duration::from_secs(10),
            "the write never blocks past the deadline, took {:?}",
            started.elapsed()
        );
    }

    #[test]
    fn a_fake_old_tmux_never_reads_as_copied() {
        // The review's failing case: a tmux that exits 1 (an old
        // one, without `-w`) must end in a not-confirmed word,
        // never in a copy word.
        let mut fakes = Fakes::succeeding();
        fakes.load_ok = false;
        let outcome = fakes.copy("https://example.com/repo-a/38", true);
        assert_ne!(
            outcome,
            CopyOutcome::ViaTmux,
            "no confirmed copy off a refusal"
        );
        assert_ne!(
            outcome,
            CopyOutcome::SentToTerminal,
            "the inside-tmux send names its failed first step"
        );
        let line = match &outcome {
            CopyOutcome::TmuxFailedSentToTerminal(reason) => match reason {
                CopyReason::TmuxTooOld => {
                    crate::words::tmux_failed_sent_line(crate::words::COPY_TMUX_TOO_OLD, "u")
                }
                CopyReason::TmuxNoAnswer => {
                    crate::words::tmux_failed_sent_line(crate::words::TMUX_DID_NOT_ANSWER, "u")
                }
                _ => panic!("an old tmux names its own reason, got {reason:?}"),
            },
            other => panic!("an old tmux sends after failing, got {other:?}"),
        };
        assert!(
            line.contains("not confirmed"),
            "the old-tmux line says not confirmed, got {line:?}"
        );
        assert!(
            !line.contains(crate::words::COPIED_THROUGH_TMUX),
            "the old-tmux line never claims a copy, got {line:?}"
        );
    }

    #[test]
    fn the_tmux_runner_gets_the_text_not_a_shell_string() {
        let seen: Rc<Cell<Option<String>>> = Rc::new(Cell::new(None));
        let seen_each = Rc::clone(&seen);
        let run_load = move |text: &str| {
            seen_each.set(Some(text.to_string()));
            Ok(())
        };
        let read_clipboard = || -> io::Result<String> { Ok("external".to_string()) };
        let write_terminal = |_: &[u8]| -> io::Result<()> {
            panic!("the tmux route wins, so no terminal write runs");
        };
        assert_eq!(
            copy_to_clipboard(
                "https://example.com/repo-a/38",
                true,
                &run_load,
                &read_clipboard,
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

    #[test]
    fn the_tmux_wait_is_bounded_at_a_second_and_a_half() {
        assert_eq!(
            TMUX_WAIT_TIMEOUT,
            std::time::Duration::from_millis(1500),
            "a wedged server fails the route after 1.5 s, never stalls the copy"
        );
    }
}
