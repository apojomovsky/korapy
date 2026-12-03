//! The one place the built-for versions are named.
//!
//! `BUILT_API_VERSION` mirrors `serve.API_VERSION` and
//! `BUILT_SCHEMA_VERSION` mirrors `snapshot.SCHEMA_VERSION`.
//! `tests/test_tui_contract.py` pins them equal; bump them here only
//! when the TUI is rebuilt against a new server pair.

/// The dashboard API major this binary was built for.
pub const BUILT_API_VERSION: u32 = 1;
/// The snapshot schema this binary was built for.
pub const BUILT_SCHEMA_VERSION: u32 = 11;

/// Default poll interval in seconds (the web `POLL_MS`, 5 s).
pub const POLL_S_DEFAULT: u64 = 5;
/// Poll backoff ceiling in seconds (section 2.4).
pub const POLL_BACKOFF_MAX_S: u64 = 30;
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
    fn version_names_the_crate_and_the_built_for_pair() {
        // T6: `--version` prints the crate version plus the API and
        // schema pair the binary was built against, so an operator
        // can see a stale TUI before its footer warns them.
        let line = version_string();
        assert_eq!(
            line,
            format!(
                "korapy-tui {} (api {} schema {})",
                env!("CARGO_PKG_VERSION"),
                BUILT_API_VERSION,
                BUILT_SCHEMA_VERSION
            )
        );
        assert!(line.starts_with("korapy-tui "), "{line:?}");
        assert!(line.contains(&format!("api {BUILT_API_VERSION}")));
        assert!(line.contains(&format!("schema {BUILT_SCHEMA_VERSION}")));
    }
}
