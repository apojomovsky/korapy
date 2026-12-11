//! The terminal guard: raw mode, the alternate screen, bracketed
//! paste and the hidden cursor all leave with the program on every
//! exit path, including a panic hook and a signal watcher for
//! SIGTERM, SIGHUP and SIGINT.
//!
//! One `restore_terminal` runs every step (bracketed paste off, raw
//! mode off, alternate screen left, cursor shown); `Drop`, the
//! panic hook and the signal watcher all call it, so the paths can
//! never disagree. Bracketed paste matters for correctness, not
//! convenience: without mode 2004 a multi-line paste arrives as
//! keystrokes (`Enter` per line), and the answer flow would send
//! half-pasted text.

/// The guard: restores the terminal when dropped. It holds the
/// backend it restores through, so `Drop`, the panic hook and the
/// signal watcher call the same `restore_with` on the same steps
/// and can never disagree.
pub struct TerminalGuard {
    active: bool,
    backend: Option<Box<dyn RestoreBackend + Send>>,
}

impl std::fmt::Debug for TerminalGuard {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("TerminalGuard")
            .field("active", &self.active)
            .finish_non_exhaustive()
    }
}

impl TerminalGuard {
    /// Take the terminal: raw mode, then the alternate screen,
    /// then a hidden cursor. A later step failing undoes the
    /// earlier ones, so a failed take leaves the terminal as it
    /// was; the guard only exists once every step succeeded.
    pub fn take() -> std::io::Result<Self> {
        Self::take_with(Box::new(CrosstermBackend))
    }

    /// Take the terminal through an injected backend. Tests use
    /// this to prove the enter order and the partial-failure
    /// unwind; production uses `take`.
    pub fn take_with(mut backend: Box<dyn RestoreBackend + Send>) -> std::io::Result<Self> {
        backend.enable_raw_mode()?;
        if let Err(e) = backend.enter_alternate_screen() {
            backend.disable_raw_mode();
            return Err(e);
        }
        if let Err(e) = backend.hide_cursor() {
            backend.leave_alternate_screen();
            backend.disable_raw_mode();
            return Err(e);
        }
        if let Err(e) = backend.enable_bracketed_paste() {
            backend.show_cursor();
            backend.leave_alternate_screen();
            backend.disable_raw_mode();
            return Err(e);
        }
        Ok(TerminalGuard {
            active: true,
            backend: Some(backend),
        })
    }

    /// A guard restoring through an injected backend. Tests use this
    /// to prove the restore steps; production uses `take`.
    pub fn with_backend(backend: Box<dyn RestoreBackend + Send>) -> Self {
        TerminalGuard {
            active: true,
            backend: Some(backend),
        }
    }

    /// Whether the guard currently holds the terminal.
    pub fn is_active(&self) -> bool {
        self.active
    }

    /// Give the terminal back early: the same restore drop runs.
    /// A second call (including the one `Drop` makes) is a no-op,
    /// so an explicit `restore` followed by `Drop` restores once.
    pub fn restore(&mut self) {
        if !self.active {
            return;
        }
        if let Some(backend) = self.backend.as_mut() {
            restore_with(&mut **backend);
        }
        self.active = false;
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        self.restore();
    }
}

/// The raw-mode-only guard for the OSC 11 background query: raw mode
/// on while it lives, off when it drops. The query holds this, never
/// the full take: in cooked mode the tty echoes the terminal's reply
/// onto the main screen and canonical mode withholds reply bytes
/// until a newline, so the reply must be asked for and read in raw
/// mode. The alternate screen still opens after the theme lands.
pub struct RawModeGuard {
    active: bool,
    backend: Option<Box<dyn RestoreBackend + Send>>,
}

impl RawModeGuard {
    /// Hold raw mode through the real backend.
    pub fn take() -> std::io::Result<Self> {
        Self::take_with(Box::new(CrosstermBackend))
    }

    /// Hold raw mode through an injected backend. Tests use this to
    /// prove the hold and the restore; production uses `take`.
    pub fn take_with(mut backend: Box<dyn RestoreBackend + Send>) -> std::io::Result<Self> {
        backend.enable_raw_mode()?;
        Ok(RawModeGuard {
            active: true,
            backend: Some(backend),
        })
    }

    /// Whether the guard currently holds raw mode.
    pub fn is_active(&self) -> bool {
        self.active
    }

    /// Give raw mode back early: the same restore drop runs. A
    /// second call (including the one `Drop` makes) is a no-op, so an
    /// explicit `restore` followed by `Drop` restores once.
    pub fn restore(&mut self) {
        if !self.active {
            return;
        }
        if let Some(backend) = self.backend.as_mut() {
            backend.disable_raw_mode();
        }
        self.active = false;
    }
}

impl Drop for RawModeGuard {
    fn drop(&mut self) {
        self.restore();
    }
}

/// The injected seam behind `take` and `restore_terminal`:
/// the real backend runs crossterm, and tests inject a recording
/// fake. The enter steps mirror the restore steps one for one.
pub trait RestoreBackend {
    /// Enter raw mode.
    fn enable_raw_mode(&mut self) -> std::io::Result<()>;
    /// Enter the alternate screen.
    fn enter_alternate_screen(&mut self) -> std::io::Result<()>;
    /// Hide the cursor.
    fn hide_cursor(&mut self) -> std::io::Result<()>;
    /// Ask the terminal to wrap pastes (mode 2004), so a paste
    /// arrives as one event instead of keystrokes.
    fn enable_bracketed_paste(&mut self) -> std::io::Result<()>;
    /// Stop wrapping pastes.
    fn disable_bracketed_paste(&mut self);
    /// Leave raw mode.
    fn disable_raw_mode(&mut self);
    /// Leave the alternate screen.
    fn leave_alternate_screen(&mut self);
    /// Show the cursor.
    fn show_cursor(&mut self);
}

struct CrosstermBackend;

impl RestoreBackend for CrosstermBackend {
    fn enable_raw_mode(&mut self) -> std::io::Result<()> {
        crossterm::terminal::enable_raw_mode()
    }

    fn enter_alternate_screen(&mut self) -> std::io::Result<()> {
        crossterm::execute!(std::io::stdout(), crossterm::terminal::EnterAlternateScreen)?;
        Ok(())
    }

    fn hide_cursor(&mut self) -> std::io::Result<()> {
        crossterm::execute!(std::io::stdout(), crossterm::cursor::Hide)?;
        Ok(())
    }

    fn enable_bracketed_paste(&mut self) -> std::io::Result<()> {
        crossterm::execute!(std::io::stdout(), crossterm::event::EnableBracketedPaste)?;
        Ok(())
    }

    fn disable_bracketed_paste(&mut self) {
        let _ = crossterm::execute!(std::io::stdout(), crossterm::event::DisableBracketedPaste);
    }

    fn disable_raw_mode(&mut self) {
        let _ = crossterm::terminal::disable_raw_mode();
    }

    fn leave_alternate_screen(&mut self) {
        let _ = crossterm::execute!(std::io::stdout(), crossterm::terminal::LeaveAlternateScreen);
    }

    fn show_cursor(&mut self) {
        let _ = crossterm::execute!(std::io::stdout(), crossterm::cursor::Show);
    }
}

/// Run every restore step against one backend, in order:
/// bracketed paste off first (so no more paste events arrive),
/// then raw mode, the screen and the cursor.
pub fn restore_with(backend: &mut (impl RestoreBackend + ?Sized)) {
    backend.disable_bracketed_paste();
    backend.disable_raw_mode();
    backend.leave_alternate_screen();
    backend.show_cursor();
}

/// Restore the terminal: bracketed paste off, raw mode off,
/// alternate screen left, cursor shown. Called from `Drop`, the
/// panic hook and the signal watcher alike.
pub fn restore_terminal() {
    restore_with(&mut CrosstermBackend);
}

/// The OSC 52 clipboard-write sequence for `text`: what `y` sends so
/// the ticket URL lands in the terminal clipboard. The payload is
/// base64 rolled by hand (no new dependency for one escape): the
/// standard alphabet with `=` padding. Terminals that refuse the
/// sequence ignore it; the prompt-row flash carries the same URL
/// either way, so the copy never reads as silent.
pub fn osc52_copy(text: &str) -> String {
    format!("\x1b]52;c;{}\x07", base64_encode(text.as_bytes()))
}

/// The standard base64 alphabet with `=` padding, over bytes only:
/// the output is plain ASCII, so it can never move the cursor.
fn base64_encode(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let mut triple: u32 = 0;
        for (i, &byte) in chunk.iter().enumerate() {
            triple |= (byte as u32) << (8 * (2 - i));
        }
        for i in 0..chunk.len() + 1 {
            let shift = 6 * (3 - i);
            out.push(ALPHABET[((triple >> shift) & 0x3F) as usize] as char);
        }
        for _ in chunk.len() + 1..4 {
            out.push('=');
        }
    }
    out
}

/// Install the panic hook that restores the terminal first, so a
/// crash never leaves a broken terminal behind. The hook restores
/// through the injected backend, exactly like the guard's drop.
pub fn install_panic_hook_with(backend: Box<dyn RestoreBackend + Send>) {
    let hook = std::panic::take_hook();
    let backend = std::sync::Mutex::new(backend);
    std::panic::set_hook(Box::new(move |info| {
        if let Ok(mut backend) = backend.lock() {
            restore_with(&mut **backend);
        }
        hook(info);
    }));
}

/// Install the panic hook restoring through the real backend.
pub fn install_panic_hook() {
    install_panic_hook_with(Box::new(CrosstermBackend));
}

/// The signals the watcher owns: termination, hangup and interrupt.
/// A plain `kill`, a terminal hangup and `Ctrl-C` from another
/// process all kill without running `Drop`, so the watcher restores
/// first on exactly these three. (`Ctrl-C` from our own terminal
/// never reaches us as a signal: raw mode turns it into a key event
/// the core quits on.)
pub const RESTORE_SIGNALS: [std::os::raw::c_int; 3] = [
    signal_hook::consts::SIGTERM,
    signal_hook::consts::SIGHUP,
    signal_hook::consts::SIGINT,
];

/// Whether `signum` is one of the terminal-restoring signals. Pure:
/// the watcher and its tests share this decision.
pub fn is_restore_signal(signum: std::os::raw::c_int) -> bool {
    RESTORE_SIGNALS.contains(&signum)
}

/// Wait for the first watched signal, then run `on_signal` with its
/// number and return. Anything else never arrives: only the watched
/// signals are registered, and the filter keeps that decision pure
/// and testable. The production `on_signal` restores the terminal
/// and exits with 128 plus the signal number; tests inject a recorder.
pub fn wait_for_restore_signal(
    signals: &mut signal_hook::iterator::Signals,
    on_signal: impl FnOnce(std::os::raw::c_int),
) {
    for signum in signals.forever() {
        if is_restore_signal(signum) {
            on_signal(signum);
            return;
        }
    }
}

/// The conventional exit status after a caught terminal signal:
/// 128 plus the signal number. Pure, so the watcher and its tests
/// share the mapping.
pub fn signal_exit_code(signum: std::os::raw::c_int) -> i32 {
    128 + signum
}

/// Restore through `restore`, then leave with `signal_exit_code`
/// through `exit`. The production `exit` never returns
/// (`std::process::exit`), so the guard's later `Drop` is a no-op
/// and the restore runs exactly once; tests inject recorders for
/// both steps to pin that.
fn restore_then_exit(signum: std::os::raw::c_int, restore: impl FnOnce(), exit: impl FnOnce(i32)) {
    restore();
    exit(signal_exit_code(signum));
}

/// Restore the terminal after a caught signal, then exit with the
/// conventional 128-plus-signal status. The exit never returns, so
/// the guard's `Drop` cannot restore a second time.
fn restore_and_die(signum: std::os::raw::c_int) {
    restore_then_exit(signum, restore_terminal, |code| std::process::exit(code));
}

/// Spawn the thread restoring the terminal on SIGTERM, SIGHUP and
/// SIGINT: the first of the three restores through the real backend
/// and the process exits with 128 plus the signal number. The handler runs off the
/// event loop (signals deliver to this thread's pipe, never to a
/// signal-unsafe hook), so a blocked UI thread cannot delay the
/// restore. The returned handle pins the watcher to the terminal
/// guard's lifetime: dropping it never stops the watch, the process
/// dying does.
pub fn spawn_signal_restore() -> std::io::Result<std::thread::JoinHandle<()>> {
    let mut signals = signal_hook::iterator::Signals::new(RESTORE_SIGNALS)?;
    Ok(std::thread::spawn(move || {
        wait_for_restore_signal(&mut signals, restore_and_die);
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};

    struct Recording {
        calls: Vec<&'static str>,
    }

    impl Recording {
        fn ok() -> Self {
            Recording { calls: Vec::new() }
        }
    }

    impl RestoreBackend for Recording {
        fn enable_raw_mode(&mut self) -> std::io::Result<()> {
            self.calls.push("enable_raw");
            Ok(())
        }

        fn enter_alternate_screen(&mut self) -> std::io::Result<()> {
            self.calls.push("enter_screen");
            Ok(())
        }

        fn hide_cursor(&mut self) -> std::io::Result<()> {
            self.calls.push("hide_cursor");
            Ok(())
        }

        fn enable_bracketed_paste(&mut self) -> std::io::Result<()> {
            self.calls.push("enable_paste");
            Ok(())
        }

        fn disable_bracketed_paste(&mut self) {
            self.calls.push("paste");
        }

        fn disable_raw_mode(&mut self) {
            self.calls.push("raw");
        }

        fn leave_alternate_screen(&mut self) {
            self.calls.push("screen");
        }

        fn show_cursor(&mut self) {
            self.calls.push("cursor");
        }
    }

    /// A backend the test still owns after the guard drops it.
    /// It fails on one named enter step when asked, recording
    /// every step including the failing attempt, so the unwind
    /// after it is visible in order.
    struct SharedRecording {
        calls: Arc<Mutex<Vec<&'static str>>>,
        fail_on: Option<&'static str>,
    }

    impl SharedRecording {
        fn with_calls(calls: &Arc<Mutex<Vec<&'static str>>>) -> Self {
            SharedRecording {
                calls: Arc::clone(calls),
                fail_on: None,
            }
        }

        fn failing(calls: &Arc<Mutex<Vec<&'static str>>>, fail_on: &'static str) -> Self {
            SharedRecording {
                calls: Arc::clone(calls),
                fail_on: Some(fail_on),
            }
        }

        fn answer(&self, step: &'static str) -> std::io::Result<()> {
            if self.fail_on == Some(step) {
                Err(std::io::Error::new(
                    std::io::ErrorKind::Other,
                    "a step failed",
                ))
            } else {
                Ok(())
            }
        }
    }

    impl RestoreBackend for SharedRecording {
        fn enable_raw_mode(&mut self) -> std::io::Result<()> {
            self.calls.lock().unwrap().push("enable_raw");
            self.answer("enable_raw")
        }

        fn enter_alternate_screen(&mut self) -> std::io::Result<()> {
            self.calls.lock().unwrap().push("enter_screen");
            self.answer("enter_screen")
        }

        fn hide_cursor(&mut self) -> std::io::Result<()> {
            self.calls.lock().unwrap().push("hide_cursor");
            self.answer("hide_cursor")
        }

        fn enable_bracketed_paste(&mut self) -> std::io::Result<()> {
            self.calls.lock().unwrap().push("enable_paste");
            self.answer("enable_paste")
        }

        fn disable_bracketed_paste(&mut self) {
            self.calls.lock().unwrap().push("paste");
        }

        fn disable_raw_mode(&mut self) {
            self.calls.lock().unwrap().push("raw");
        }

        fn leave_alternate_screen(&mut self) {
            self.calls.lock().unwrap().push("screen");
        }

        fn show_cursor(&mut self) {
            self.calls.lock().unwrap().push("cursor");
        }
    }

    #[test]
    fn with_backend_holds_an_active_guard() {
        // `take` builds the real backend, so no test calls it: the
        // injected backend proves the guard starts active instead.
        let guard = TerminalGuard::with_backend(Box::new(Recording::ok()));
        assert!(guard.is_active());
    }

    #[test]
    fn raw_guard_holds_raw_mode_then_drop_restores_it() {
        // `take` is never called: no test touches the real
        // terminal. The injected backend proves the raw-only hold
        // enters raw mode and nothing else, and the drop restores
        // exactly that.
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let guard = RawModeGuard::take_with(Box::new(SharedRecording::with_calls(&calls)));
            let guard = guard.expect("take holds raw mode");
            assert!(guard.is_active());
            assert_eq!(
                *calls.lock().unwrap(),
                ["enable_raw"],
                "the raw hold enters raw mode and opens no screen"
            );
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw", "raw"],
            "drop leaves raw mode again and nothing else"
        );
    }

    #[test]
    fn raw_guard_restore_then_drop_restores_exactly_once() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let mut guard = RawModeGuard::take_with(Box::new(SharedRecording::with_calls(&calls)))
                .expect("take holds raw mode");
            guard.restore();
            assert!(!guard.is_active());
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw", "raw"],
            "explicit restore plus drop restores exactly once"
        );
    }

    #[test]
    fn raw_guard_failing_enable_restores_nothing() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let result =
            RawModeGuard::take_with(Box::new(SharedRecording::failing(&calls, "enable_raw")));
        assert!(result.is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw"],
            "a failed hold undoes nothing: raw mode never engaged"
        );
    }

    #[test]
    fn take_enters_raw_mode_screen_and_cursor_in_order() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let guard = TerminalGuard::take_with(Box::new(SharedRecording::with_calls(&calls)));
        let guard = guard.expect("take succeeds");
        assert!(guard.is_active());
        // The guard is still alive here, so no restore step has
        // run yet: this pins the enter order alone. The drop at
        // the end of the test restores, like every other guard.
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw", "enter_screen", "hide_cursor", "enable_paste"],
            "take enters raw mode, the alternate screen, the cursor hide and bracketed paste"
        );
    }

    #[test]
    fn take_failing_raw_mode_leaves_no_side_effects() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let result =
            TerminalGuard::take_with(Box::new(SharedRecording::failing(&calls, "enable_raw")));
        assert!(result.is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw"],
            "a failed first step undoes nothing: nothing ran before it"
        );
    }

    #[test]
    fn take_failing_screen_unwinds_raw_mode() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let result =
            TerminalGuard::take_with(Box::new(SharedRecording::failing(&calls, "enter_screen")));
        assert!(result.is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw", "enter_screen", "raw"],
            "a failed screen step leaves raw mode again"
        );
    }

    #[test]
    fn take_failing_cursor_unwinds_screen_and_raw_mode() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let result =
            TerminalGuard::take_with(Box::new(SharedRecording::failing(&calls, "hide_cursor")));
        assert!(result.is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            ["enable_raw", "enter_screen", "hide_cursor", "screen", "raw"],
            "a failed cursor step leaves the screen and raw mode again"
        );
    }

    #[test]
    fn take_failing_paste_unwinds_cursor_screen_and_raw_mode() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let result =
            TerminalGuard::take_with(Box::new(SharedRecording::failing(&calls, "enable_paste")));
        assert!(result.is_err());
        assert_eq!(
            *calls.lock().unwrap(),
            [
                "enable_raw",
                "enter_screen",
                "hide_cursor",
                "enable_paste",
                "cursor",
                "screen",
                "raw"
            ],
            "a failed paste step shows the cursor and leaves the screen and raw mode again"
        );
    }

    #[test]
    fn take_then_drop_restores_exactly_what_take_entered() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let guard = TerminalGuard::take_with(Box::new(SharedRecording::with_calls(&calls)));
            assert!(guard.is_ok());
        }
        assert_eq!(
            *calls.lock().unwrap(),
            [
                "enable_raw",
                "enter_screen",
                "hide_cursor",
                "enable_paste",
                "paste",
                "raw",
                "screen",
                "cursor",
            ],
            "drop disables paste first, then restores raw mode, the screen and the cursor"
        );
    }

    #[test]
    fn drop_restores_the_terminal() {
        // The recording backend stands in for crossterm: no real
        // terminal call runs, and the drop proves all three steps.
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let guard = TerminalGuard::with_backend(Box::new(SharedRecording::with_calls(&calls)));
            assert!(guard.is_active());
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["paste", "raw", "screen", "cursor"],
            "drop disables paste first, then raw mode, the screen and the cursor"
        );
    }

    #[test]
    fn restore_runs_the_same_steps_as_drop() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let mut guard = TerminalGuard::with_backend(Box::new(SharedRecording::with_calls(&calls)));
        guard.restore();
        assert!(!guard.is_active());
        assert_eq!(
            *calls.lock().unwrap(),
            ["paste", "raw", "screen", "cursor"],
            "restore actually restores, exactly what drop does"
        );
    }

    #[test]
    fn restore_then_drop_restores_exactly_once() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let mut guard =
                TerminalGuard::with_backend(Box::new(SharedRecording::with_calls(&calls)));
            guard.restore();
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["paste", "raw", "screen", "cursor"],
            "explicit restore plus drop restores exactly once"
        );
    }

    #[test]
    fn restore_runs_every_step_in_order() {
        let mut backend = Recording::ok();
        restore_with(&mut backend);
        assert_eq!(backend.calls, ["paste", "raw", "screen", "cursor"]);
    }

    /// The panic hook is process-wide, so the test swapping it holds
    /// this lock: parallel tests never see each other's hook.
    #[cfg(test)]
    static PANIC_HOOK_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn restore_signals_are_term_hup_and_int() {
        use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM};
        assert_eq!(
            RESTORE_SIGNALS,
            [SIGTERM, SIGHUP, SIGINT],
            "the watcher owns exactly termination, hangup and interrupt"
        );
    }

    #[test]
    fn is_restore_signal_matches_only_the_watched_three() {
        use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM, SIGUSR1, SIGWINCH};
        for signum in [SIGTERM, SIGHUP, SIGINT] {
            assert!(
                is_restore_signal(signum),
                "signal {signum} must restore the terminal"
            );
        }
        for signum in [SIGUSR1, SIGWINCH, 0] {
            assert!(
                !is_restore_signal(signum),
                "signal {signum} must not restore the terminal"
            );
        }
    }

    /// Signal dispositions are process-wide, so the tests raising
    /// real signals hold this lock: an outside SIGTERM sent to the
    /// test runner mid-test is never mistaken for a test signal.
    #[cfg(test)]
    static SIGNAL_TEST_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn signal_exit_code_is_128_plus_the_signal() {
        use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM};
        assert_eq!(signal_exit_code(SIGTERM), 128 + SIGTERM);
        assert_eq!(signal_exit_code(SIGHUP), 128 + SIGHUP);
        assert_eq!(signal_exit_code(SIGINT), 128 + SIGINT);
    }

    #[test]
    fn signal_restore_then_drop_restores_exactly_once() {
        // The simulated signal path restores through the guard, then
        // the guard drops: the shared recorder pins that the two
        // together restore once, and that the exit carries 128 plus
        // the signal number. The production exit never returns, so
        // the drop stays a no-op there too.
        for signum in RESTORE_SIGNALS {
            let calls = Arc::new(Mutex::new(Vec::new()));
            let mut seen_code = None;
            {
                let mut guard =
                    TerminalGuard::with_backend(Box::new(SharedRecording::with_calls(&calls)));
                restore_then_exit(
                    signum,
                    || guard.restore(),
                    |code| {
                        seen_code = Some(code);
                    },
                );
            }
            assert_eq!(
                *calls.lock().unwrap(),
                ["paste", "raw", "screen", "cursor"],
                "signal {signum} plus drop restores exactly once",
            );
            assert_eq!(
                seen_code,
                Some(128 + signum),
                "signal {signum} exits with 128 plus the signal number",
            );
        }
    }

    #[test]
    fn explicit_restore_then_signal_restore_restores_exactly_once() {
        // The guard's explicit restore already ran before the signal
        // arrived: the simulated signal path restores through the
        // same guard, so the recorder still sees exactly one restore.
        for signum in RESTORE_SIGNALS {
            let calls = Arc::new(Mutex::new(Vec::new()));
            let mut seen_code = None;
            {
                let mut guard =
                    TerminalGuard::with_backend(Box::new(SharedRecording::with_calls(&calls)));
                guard.restore();
                restore_then_exit(
                    signum,
                    || guard.restore(),
                    |code| {
                        seen_code = Some(code);
                    },
                );
            }
            assert_eq!(
                *calls.lock().unwrap(),
                ["paste", "raw", "screen", "cursor"],
                "explicit restore plus signal {signum} restores exactly once",
            );
            assert_eq!(
                seen_code,
                Some(128 + signum),
                "signal {signum} exits with 128 plus the signal number",
            );
        }
    }

    #[test]
    fn the_watcher_restores_the_terminal_for_each_watched_signal() {
        // Each watched signal is really delivered to the watcher: the
        // recorder (not the dying production action) runs, so the
        // test process survives its own signals.
        let _lock = SIGNAL_TEST_LOCK.lock().unwrap();
        use signal_hook::iterator::Signals;
        use std::os::raw::c_int;
        use std::sync::mpsc;
        use std::time::Duration;

        for signum in RESTORE_SIGNALS {
            let mut signals = Signals::new([signum]).expect("register one watched signal");
            let calls: Arc<Mutex<Vec<&'static str>>> = Arc::new(Mutex::new(Vec::new()));
            let (tx, rx) = mpsc::channel::<c_int>();
            let worker_calls = Arc::clone(&calls);
            let handle = std::thread::spawn(move || {
                wait_for_restore_signal(&mut signals, |sig| {
                    let mut backend = SharedRecording::with_calls(&worker_calls);
                    restore_with(&mut backend);
                    let _ = tx.send(sig);
                });
            });
            signal_hook::low_level::raise(signum).expect("raise the watched signal");
            let got = rx
                .recv_timeout(Duration::from_secs(5))
                .expect("the watcher answers the raised signal");
            handle.join().expect("the watcher returns after one signal");
            assert_eq!(got, signum, "the watcher reports which signal fired");
            assert_eq!(
                *calls.lock().unwrap(),
                ["paste", "raw", "screen", "cursor"],
                "signal {signum} disables paste, then runs raw mode off, screen left, cursor shown"
            );
        }
    }

    #[test]
    fn base64_encodes_the_standard_vectors() {
        // The RFC 4648 section 10 vectors: the hand-rolled encoder
        // must agree byte for byte, since terminals decode it.
        for (raw, encoded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(base64_encode(raw.as_bytes()), encoded, "base64 of {raw:?}");
        }
    }

    #[test]
    fn osc52_wraps_the_url_in_the_clipboard_sequence() {
        let sequence = osc52_copy("#/t/repo-a/38");
        assert!(
            sequence.starts_with("\x1b]52;c;") && sequence.ends_with('\x07'),
            "the clipboard write opens with OSC 52 and closes with BEL, got {sequence:?}"
        );
        assert!(
            sequence
                .chars()
                .all(|c| !c.is_control() || c == '\x1b' || c == '\x07'),
            "only the framing escapes ride the sequence, got {sequence:?}"
        );
    }

    #[test]
    fn the_panic_hook_restores_through_the_injected_backend() {
        let _lock = PANIC_HOOK_LOCK.lock().unwrap();
        let calls: Arc<Mutex<Vec<&'static str>>> = Arc::new(Mutex::new(Vec::new()));
        let previous = std::panic::take_hook();
        install_panic_hook_with(Box::new(SharedRecording::with_calls(&calls)));
        let _ = std::panic::catch_unwind(|| panic!("a test panic restores first"));
        // Put the previous hook back so no other test sees this one.
        let _ = std::panic::take_hook();
        std::panic::set_hook(previous);
        assert_eq!(
            *calls.lock().unwrap(),
            ["paste", "raw", "screen", "cursor"],
            "the hook restores before the previous hook runs"
        );
    }
}
