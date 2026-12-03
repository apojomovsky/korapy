//! The terminal guard: raw mode and the alternate screen leave
//! with the program on every exit path, including a panic hook.
//!
//! One `restore_terminal` runs every step (raw mode off, alternate
//! screen left, cursor shown); `Drop` and the panic hook both call
//! it, so the two paths can never disagree.

/// The guard: restores the terminal when dropped. It holds the
/// backend it restores through, so `Drop` and the panic hook call
/// the same `restore_with` on the same steps and can never disagree.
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
    /// Take the terminal: raw mode plus the alternate screen.
    /// Stubbed in T1: T2 owns the real crossterm calls.
    pub fn take() -> std::io::Result<Self> {
        Ok(TerminalGuard::with_backend(Box::new(CrosstermBackend)))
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

/// The injected seam behind `restore_terminal`: the real backend
/// runs crossterm, and tests inject a recording fake.
pub trait RestoreBackend {
    /// Leave raw mode.
    fn disable_raw_mode(&mut self);
    /// Leave the alternate screen.
    fn leave_alternate_screen(&mut self);
    /// Show the cursor.
    fn show_cursor(&mut self);
}

struct CrosstermBackend;

impl RestoreBackend for CrosstermBackend {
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

/// Run every restore step against one backend, in order.
pub fn restore_with(backend: &mut (impl RestoreBackend + ?Sized)) {
    backend.disable_raw_mode();
    backend.leave_alternate_screen();
    backend.show_cursor();
}

/// Restore the terminal: raw mode off, alternate screen left,
/// cursor shown. Called from `Drop` and the panic hook alike.
pub fn restore_terminal() {
    restore_with(&mut CrosstermBackend);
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Mutex};

    struct Recording {
        calls: Vec<&'static str>,
    }

    impl RestoreBackend for Recording {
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
    struct SharedRecording {
        calls: Arc<Mutex<Vec<&'static str>>>,
    }

    impl RestoreBackend for SharedRecording {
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
        let guard = TerminalGuard::with_backend(Box::new(Recording { calls: Vec::new() }));
        assert!(guard.is_active());
    }

    #[test]
    fn drop_restores_the_terminal() {
        // The recording backend stands in for crossterm: no real
        // terminal call runs, and the drop proves all three steps.
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let guard = TerminalGuard::with_backend(Box::new(SharedRecording {
                calls: Arc::clone(&calls),
            }));
            assert!(guard.is_active());
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["raw", "screen", "cursor"],
            "drop runs raw mode off, alternate screen left, cursor shown"
        );
    }

    #[test]
    fn restore_runs_the_same_steps_as_drop() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        let mut guard = TerminalGuard::with_backend(Box::new(SharedRecording {
            calls: Arc::clone(&calls),
        }));
        guard.restore();
        assert!(!guard.is_active());
        assert_eq!(
            *calls.lock().unwrap(),
            ["raw", "screen", "cursor"],
            "restore actually restores, exactly what drop does"
        );
    }

    #[test]
    fn restore_then_drop_restores_exactly_once() {
        let calls = Arc::new(Mutex::new(Vec::new()));
        {
            let mut guard = TerminalGuard::with_backend(Box::new(SharedRecording {
                calls: Arc::clone(&calls),
            }));
            guard.restore();
        }
        assert_eq!(
            *calls.lock().unwrap(),
            ["raw", "screen", "cursor"],
            "explicit restore plus drop restores exactly once"
        );
    }

    #[test]
    fn restore_runs_every_step_in_order() {
        let mut backend = Recording { calls: Vec::new() };
        restore_with(&mut backend);
        assert_eq!(backend.calls, ["raw", "screen", "cursor"]);
    }

    /// The panic hook is process-wide, so the test swapping it holds
    /// this lock: parallel tests never see each other's hook.
    #[cfg(test)]
    static PANIC_HOOK_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn the_panic_hook_restores_through_the_injected_backend() {
        let _lock = PANIC_HOOK_LOCK.lock().unwrap();
        let calls: Arc<Mutex<Vec<&'static str>>> = Arc::new(Mutex::new(Vec::new()));
        let previous = std::panic::take_hook();
        install_panic_hook_with(Box::new(SharedRecording {
            calls: Arc::clone(&calls),
        }));
        let _ = std::panic::catch_unwind(|| panic!("a test panic restores first"));
        // Put the previous hook back so no other test sees this one.
        let _ = std::panic::take_hook();
        std::panic::set_hook(previous);
        assert_eq!(
            *calls.lock().unwrap(),
            ["raw", "screen", "cursor"],
            "the hook restores before the previous hook runs"
        );
    }
}
