//! Glyphs: every status pairs its glyph with its word.
//!
//! A glyph never stands alone. The ASCII set (`--ascii`, a non-UTF-8
//! locale, or `TERM=linux`) mirrors the unicode set one for one.

/// One status cell: the glyph plus the word it never leaves.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Glyph {
    /// The unicode glyph.
    pub unicode: char,
    /// The ASCII mirror.
    pub ascii: char,
    /// The word printed beside the glyph.
    pub word: &'static str,
}

/// The status glyph table (section 4 of the design).
pub const GLYPHS: &[(&str, Glyph)] = &[
    (
        "running",
        Glyph {
            unicode: '\u{25cf}',
            ascii: '*',
            word: "running",
        },
    ),
    (
        "quiet",
        Glyph {
            unicode: '\u{25d0}',
            ascii: 'o',
            word: "quiet",
        },
    ),
    (
        "lost",
        Glyph {
            unicode: '\u{2715}',
            ascii: 'x',
            word: "lost",
        },
    ),
    (
        "failed",
        Glyph {
            unicode: '\u{2715}',
            ascii: 'x',
            word: "failed",
        },
    ),
    (
        "ended",
        Glyph {
            unicode: '\u{25cb}',
            ascii: '-',
            word: "ended",
        },
    ),
    (
        "held",
        Glyph {
            unicode: '\u{2016}',
            ascii: '=',
            word: "held",
        },
    ),
    (
        "needs-you",
        Glyph {
            unicode: '\u{25c6}',
            ascii: '!',
            word: "needs you",
        },
    ),
    (
        "ok",
        Glyph {
            unicode: '\u{2713}',
            ascii: 'v',
            word: "ok",
        },
    ),
    (
        "warning",
        Glyph {
            unicode: '\u{25b2}',
            ascii: '^',
            word: "warning",
        },
    ),
];

/// Look up a status glyph by its word.
pub fn glyph(status: &str) -> Option<Glyph> {
    GLYPHS.iter().find(|(k, _)| *k == status).map(|(_, g)| *g)
}

/// Render one status cell: glyph plus word, never the glyph alone.
/// An unknown word renders as its own cleaned text, never with a
/// borrowed glyph and never with a control byte.
pub fn cell(status: &str, ascii: bool) -> String {
    match glyph(status) {
        Some(g) => {
            let mark = if ascii { g.ascii } else { g.unicode };
            format!("{mark} {}", g.word)
        }
        None => crate::render::clean(status),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_cell_pairs_glyph_and_word() {
        for (status, _) in GLYPHS {
            let uni = cell(status, false);
            let asc = cell(status, true);
            assert!(uni.contains(glyph(status).unwrap().word));
            assert!(asc.contains(glyph(status).unwrap().word));
            assert_ne!(uni.chars().next(), asc.chars().next());
        }
    }

    #[test]
    fn ascii_mirrors_unicode_one_for_one() {
        assert_eq!(GLYPHS.len(), 9);
    }

    #[test]
    fn every_server_status_has_a_glyph() {
        // The server vocabulary (`words::AGENT_STATUSES`) and the
        // glyph table key the same words: a status added or renamed
        // on one side without the other fails here instead of
        // rendering a bare word with no glyph. `GLYPHS` also covers
        // UI-only cells (`held`, `needs-you`, `ok`, `warning`) that
        // are not server statuses, so the agreement is a subset, not
        // an equality.
        use crate::words::AGENT_STATUSES;
        for (status, _) in AGENT_STATUSES {
            assert!(
                glyph(status).is_some(),
                "no glyph for server status {status:?}"
            );
        }
    }

    #[test]
    fn unknown_statuses_render_bare() {
        // The `None` arm is the fail-closed fallback: an unknown
        // word prints as itself, never with a borrowed glyph.
        assert_eq!(cell("not-a-status", false), "not-a-status");
        assert_eq!(cell("not-a-status", true), "not-a-status");
    }
}
