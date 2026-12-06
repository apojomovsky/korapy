//! The one place the built-for versions are named.
//!
//! `BUILT_API_VERSION` mirrors `serve.API_VERSION` and
//! `BUILT_SCHEMA_VERSION` mirrors `snapshot.SCHEMA_VERSION`.
//! `tests/test_tui_contract.py` pins them equal; bump them here only
//! when the TUI is rebuilt against a new server pair.

/// The dashboard API major this binary was built for.
pub const BUILT_API_VERSION: u32 = 1;
/// The snapshot schema this binary was built for.
pub const BUILT_SCHEMA_VERSION: u32 = 14;

/// Default poll interval in seconds (the web `POLL_MS`, 5 s).
pub const POLL_S_DEFAULT: u64 = 5;
/// Poll backoff ceiling in seconds (section 2.4).
pub const POLL_BACKOFF_MAX_S: u64 = 30;

/// The snapshot retry wait after `missed` consecutive failed polls:
/// the poll interval doubling per miss to at most the design
/// ceiling. The poll scheduler and the down header share this one
/// function, so the two can never disagree: step 0 is the bare
/// interval, every later step doubles, and the ceiling wins past
/// it. The shift runs in `u128`, so no miss count and no interval
/// can overflow it.
pub fn retry_interval_s(poll_s: u64, missed: u32) -> u64 {
    let doubled = u128::from(poll_s) << missed.min(64);
    doubled.min(u128::from(POLL_BACKOFF_MAX_S)) as u64
}

/// Missed polls before panes dim, data still shown (section 2.4).
pub const MISSED_DIM_AFTER: u32 = 3;
/// Default loopback address (section 2.1).
pub const DEFAULT_ADDR: &str = "127.0.0.1:8420";
/// Crate version plus the built-for pair, for `--version`.
pub fn version_string() -> String {
    format!(
        "korapy-tui {} (api {} schema {})",
        env!("CARGO_PKG_VERSION"),
        BUILT_API_VERSION,
        BUILT_SCHEMA_VERSION
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn poll_defaults_match_the_design() {
        assert_eq!(POLL_S_DEFAULT, 5);
        assert_eq!(POLL_BACKOFF_MAX_S, 30);
        assert_eq!(MISSED_DIM_AFTER, 3);
    }

    #[test]
    fn retry_backoff_doubles_to_the_ceiling() {
        // The scheduler's walk at the default interval: one
        // interval, doubling per miss, capped at the ceiling, and
        // pinned there for every later miss.
        let waits: Vec<u64> = (0..=6).map(|missed| retry_interval_s(5, missed)).collect();
        assert_eq!(waits, vec![5, 10, 20, 30, 30, 30, 30]);
    }

    #[test]
    fn retry_backoff_caps_small_intervals_and_never_overflows() {
        assert_eq!(retry_interval_s(2, 3), 16);
        assert_eq!(retry_interval_s(2, 4), 30);
        assert_eq!(retry_interval_s(0, 3), 0);
        assert_eq!(retry_interval_s(u64::MAX, 0), POLL_BACKOFF_MAX_S);
        assert_eq!(retry_interval_s(u64::MAX, 100), POLL_BACKOFF_MAX_S);
    }

    #[test]
    fn version_names_the_crate_and_the_built_for_pair() {
        // T6: `--version` prints the crate version plus the API and
        // schema pair the binary was built against, so an operator
        // can see a stale TUI before its footer warns them. The
        // line is fully literal on purpose: a crate bump or a
        // schema bump must fail this test until the constants move
        // with it (the Python `tests/test_tui_contract.py` pins
        // them against the server as well).
        let line = version_string();
        assert_eq!(line, "korapy-tui 0.1.0 (api 1 schema 14)");
    }
}
