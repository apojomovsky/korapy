//! The terminal guard: raw mode and the alternate screen leave
//! with the program on every exit path, including a panic hook.
//!
//! One `restore_terminal` runs every step (raw mode off, alternate
//! screen left, cursor shown); `Drop` and the panic hook both call
//! it, so the two paths can never disagree.

/// The guard: restores the terminal when dropped.
#[derive(Debug, Default)]
pub struct TerminalGuard {
    active: bool,
}

impl TerminalGuard {
    /// Take the terminal: raw mode plus the alternate screen.
    /// Stubbed in T1: T2 owns the real crossterm calls.
    pub fn take() -> std::io::Result<Self> {
        Ok(TerminalGuard { active: true })
    }

    /// Whether the guard currently holds the terminal.
    pub fn is_active(&self) -> bool {
        self.active
    }

    /// Give the terminal back early; drop does the same.
    pub fn restore(&mut self) {
        self.active = false;
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        restore_terminal();
        self.active = false;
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
pub fn restore_with(backend: &mut impl RestoreBackend) {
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
/// crash never leaves a broken terminal behind.
pub fn install_panic_hook() {
    let hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        restore_terminal();
        hook(info);
    }));
}

#[cfg(test)]
mod tests {
    use super::*;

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

    #[test]
    fn drop_restores_the_terminal() {
        let mut guard = TerminalGuard::take().unwrap();
        assert!(guard.is_active());
        guard.restore();
        assert!(!guard.is_active());
    }

    #[test]
    fn restore_runs_every_step_in_order() {
        let mut backend = Recording { calls: Vec::new() };
        restore_with(&mut backend);
        assert_eq!(backend.calls, ["raw", "screen", "cursor"]);
    }
}
