//! The words module: the one table of screen words.
//!
//! Reused from the web's words table where a word exists there
//! (`src/korapy/web/next/words.js`): agent statuses, stages,
//! needs-you kinds, plus the Home and shell sentences. TUI-only
//! words (`following`, `paused, G to follow`, `terminal too small`)
//! live here and nowhere else. No screen text is built anywhere
//! else, so a wording change lands in one place.

/// Agent statuses, printed beside their glyph, never computed here.
pub const AGENT_STATUSES: [(&str, &str); 5] = [
    ("running", "output within the quiet threshold"),
    ("quiet", "no output for a while, still present"),
    ("lost", "process gone, no exit recorded"),
    ("failed", "exited with an error or timed out"),
    ("ended", "exited cleanly"),
];

/// Board stages, in pipeline order.
pub const STAGES: [&str; 7] = [
    "queued",
    "blocked",
    "working",
    "in review",
    "fixing",
    "shipping",
    "merged",
];

/// Needs-you kinds in title words, derived exactly as the web's
/// `kindTitle` derives them.
pub const NEEDS_YOU_KINDS: [(&str, &str); 7] = [
    ("decision", "Decision"),
    ("agent-lost", "Agent lost"),
    ("agent-failed", "Agent failed"),
    ("stuck", "Stuck"),
    ("ci-failed", "CI failed"),
    ("limit-blocked", "Limit blocked"),
    ("doctor", "Doctor"),
];

/// The empty-list sentence plus the rest of the verdict sentence.
pub const NOTHING_NEEDS_YOU: &str = "Nothing needs you.";
/// The chip line words.
pub const LOOP_RUNNING_PREFIX: &str = "Loop running, next pass in ";
pub const LOOP_PAUSED: &str = "Loop paused";
/// Freshness words.
pub const DATA_AS_OF: &str = "data as of ";
/// The down-state sentence.
pub const CANNOT_REACH: &str = "Cannot reach the server; showing data from ";
/// The wrong-token sentence, reusing the web's words.
pub const WRONG_TOKEN: &str = "Wrong token: this server answered 401.";
/// TUI-only words, used nowhere on the web.
pub const FOLLOWING: &str = "following";
pub const PEEK_HELD: &str = "paused, G to follow";
pub const TERMINAL_TOO_SMALL: &str = "terminal too small";

/// Words that must never reach the screen: registry and board
/// internals, not what the operator sees.
pub const BANNED: [&str; 7] = [
    "stale",
    "stalled",
    "active",
    "live",
    "unheld",
    "confirmed",
    "claimed",
];

/// The title word for a needs-you kind, mirroring the web. An
/// unknown kind prints as its own key, never an invented word.
pub fn kind_title(kind: &str) -> &str {
    for (key, title) in NEEDS_YOU_KINDS {
        if key == kind {
            return title;
        }
    }
    kind
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn web_words() -> String {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf();
        std::fs::read_to_string(root.join("src/korapy/web/next/words.js"))
            .expect("web words table reads")
    }

    #[test]
    fn the_keys_match_the_web_words_table() {
        let web = web_words();
        for (status, _) in AGENT_STATUSES {
            assert!(web.contains(status), "web words lack {status}");
        }
        for stage in STAGES {
            assert!(web.contains(stage), "web words lack {stage}");
        }
        for (kind, _) in NEEDS_YOU_KINDS {
            assert!(web.contains(kind), "web words lack {kind}");
        }
    }

    #[test]
    fn banned_words_stay_off_the_word_table() {
        let table = [
            NOTHING_NEEDS_YOU,
            LOOP_PAUSED,
            DATA_AS_OF,
            CANNOT_REACH,
            WRONG_TOKEN,
            FOLLOWING,
            PEEK_HELD,
            TERMINAL_TOO_SMALL,
        ];
        for word in table {
            for banned in BANNED {
                assert!(!word.contains(banned), "{word:?} carries banned {banned:?}");
            }
        }
    }
}
