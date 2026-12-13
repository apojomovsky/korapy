//! The panic-hook test in its own binary: installing the hook
//! swaps the process-wide panic hook, so no other test may share
//! this process. Every file directly under `tests/` builds as its
//! own crate, which is what keeps this test alone.

use korapy_tui::terminal::{install_panic_hook_with, RestoreBackend};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};

/// A backend the test still owns after the hook takes it: every
/// restore step lands in the shared calls, in order.
struct SharedRecording {
    calls: Arc<Mutex<Vec<&'static str>>>,
}

impl SharedRecording {
    fn with_calls(calls: &Arc<Mutex<Vec<&'static str>>>) -> Self {
        SharedRecording {
            calls: Arc::clone(calls),
        }
    }
}

impl RestoreBackend for SharedRecording {
    fn enable_raw_mode(&mut self) -> std::io::Result<()> {
        self.calls.lock().unwrap().push("enable_raw");
        Ok(())
    }

    fn enter_alternate_screen(&mut self) -> std::io::Result<()> {
        self.calls.lock().unwrap().push("enter_screen");
        Ok(())
    }

    fn hide_cursor(&mut self) -> std::io::Result<()> {
        self.calls.lock().unwrap().push("hide_cursor");
        Ok(())
    }

    fn enable_bracketed_paste(&mut self) -> std::io::Result<()> {
        self.calls.lock().unwrap().push("enable_paste");
        Ok(())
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
fn the_panic_hook_restores_through_the_injected_backend() {
    // Chain the ambient harness hook so a later assertion failure
    // still reaches libtest's own report: the previous hook records
    // that it ran, then hands the panic on to the captured hook.
    // The installed hook must restore first, then run this chain.
    let ambient = std::panic::take_hook();
    let previous_ran = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&previous_ran);
    std::panic::set_hook(Box::new(move |info| {
        flag.store(true, Ordering::SeqCst);
        ambient(info);
    }));
    let calls: Arc<Mutex<Vec<&'static str>>> = Arc::new(Mutex::new(Vec::new()));
    install_panic_hook_with(Box::new(SharedRecording::with_calls(&calls)));
    let _ = std::panic::catch_unwind(|| panic!("a test panic restores first"));
    assert_eq!(
        *calls.lock().unwrap(),
        ["paste", "raw", "screen", "cursor"],
        "the hook restores before the previous hook runs"
    );
    assert!(
        previous_ran.load(Ordering::SeqCst),
        "the previous hook still runs after the restore"
    );
}
