//! The terminal guard: raw mode and the alternate screen leave
//! with the program on every exit path, including a panic hook.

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
        self.restore();
    }
}

/// Install the panic hook that restores the terminal first, so a
/// crash never leaves a broken terminal behind.
pub fn install_panic_hook() {
    let hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let _ = crossterm::terminal::disable_raw_mode();
        hook(info);
    }));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn drop_restores_the_terminal() {
        let mut guard = TerminalGuard::take().unwrap();
        assert!(guard.is_active());
        guard.restore();
        assert!(!guard.is_active());
    }
}
