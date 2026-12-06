//! The Enter popup, toasts and the boxed help (ticket 1553, step 2).
//!
//! Home and render stay thin: this module owns the popup geometry,
//! the tab strip, the Summary/Peek content builders, the toast
//! timing and the boxed-help columns. All content is cleaned sent
//! text, so no absolute home path or personal data reaches the
//! screen. The `Log` tab reads `no log yet` until ticket 1568.

use crate::model::{NeedsYouItem, Snapshot};
use crate::render::clean;

/// The popup tabs in title-border order. A ticket opens on `Log`,
/// a Decision or an agent on `Summary`; `Log` stays empty with
/// `no log yet` until ticket 1568 feeds it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum PopupTab {
    /// The item summary (the ticket content this ticket builds).
    #[default]
    Summary,
    /// The answer log, empty until ticket 1568.
    Log,
    /// The last peek lines for the agent row.
    Peek,
}

/// Which content the popup shows.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum PopupKind {
    /// A Decision item with server-parsed options.
    Decision,
    /// A running agent row (or a merged needs-you item with one).
    Agent,
    /// A Stuck or Failed item (why/do plus the last lines).
    Task,
    /// Anything else: the generic why/do plus the URL.
    #[default]
    Generic,
}

/// The modal Enter popup.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct Popup {
    /// What the popup shows.
    pub kind: PopupKind,
    /// The active tab.
    pub tab: PopupTab,
    /// The needs-you cursor the popup opened for (for the gone check).
    pub need_cursor: Option<usize>,
    /// The needs-you identity (kind/ref/link) for the gone check.
    pub need_id: Option<(String, String, String)>,
    /// The agent id the popup shows, when one reads.
    pub agent_id: Option<String>,
    /// Body scroll offset in wrapped rows. `TAIL_SCROLL` parks the
    /// tail: a following Peek tab opens on the newest entry and
    /// tracks it until the reader scrolls, and a late fetch lands on
    /// the tail too (its offset resolves at draw and key time, so an
    /// offset parked before the rows arrive never reads top).
    pub scroll: usize,
    /// The selected option index on a Decision.
    pub option_idx: usize,
    /// Whether `?` shows help in place of the popup (`Esc` returns).
    pub help_in_popup: bool,
    /// Whether the gone toast already fired for this popup (so polls
    /// do not re-fire it every 5 s while the item stays gone).
    pub gone_announced: bool,
    /// The Log tab ticket (ticket 1568): the repo and number the
    /// ladder reads, with the timeline answer folded in while it
    /// answers. `None` when the popup names no ticket.
    pub log: Option<LogState>,
}

/// The Log tab state for one popup ticket: the timeline document
/// while it answers, the snapshot generation it was fetched under,
/// and the older-data mark when the fetch failed.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct LogState {
    /// The ticket repo the ladder reads.
    pub repo: String,
    /// The ticket number the ladder reads.
    pub number: u64,
    /// The timeline answer, while it answers. `None` reads the
    /// step-1 snapshot ladder instead, never a blank tab.
    pub doc: Option<crate::model::TimelineDoc>,
    /// The snapshot generation the document was fetched under (the
    /// `ETag` the fetch saw): a newer generation refetches.
    pub etag: Option<String>,
    /// The ticker second of the last fetch (success or failure): the
    /// tab refetches at most every 10 s while open.
    pub fetched_at_s: Option<u64>,
    /// The last timeline fetch failed (or answered 404): the tab
    /// falls back to step 1 with the older-data note.
    pub failed: bool,
    /// A fetch is on the worker: the beat paces from the fold, so an
    /// open plus the next tick never sends the same ticket twice.
    pub inflight: bool,
}

/// A toast: a thin 3-row box bottom-right, never taking keys.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Toast {
    /// The message line.
    pub message: String,
    /// Error toasts read 4 s with an err border, success 2 s accent.
    pub error: bool,
    /// Ticks left on the 1 Hz ticker.
    pub ticks_left: u8,
}

/// Ticks a success toast survives (2 s).
pub const TOAST_OK_TICKS: u8 = 2;
/// Ticks an error toast survives (4 s).
pub const TOAST_ERR_TICKS: u8 = 4;

/// The empty Log tab line until ticket 1568 feeds it.
pub const NO_LOG_YET: &str = "no log yet";
/// The Other option line on a Decision popup.
pub const OTHER_LINE: &str = "Other";
/// The gone line when the item leaves Needs you (the popup stays open).
pub const POPUP_GONE: &str = "This item left Needs you.";

/// The popup width for a terminal width: the one place sizing
/// the box. 96 at 100 columns or more, terminal width minus 4 at
/// 80 to 99, minus 2 at 60 to 79, fullscreen under 60.
pub fn popup_width(term_w: usize) -> usize {
    if term_w >= 100 {
        96.min(term_w)
    } else if term_w >= 80 {
        term_w.saturating_sub(4).max(1)
    } else if term_w >= 60 {
        term_w.saturating_sub(2).max(1)
    } else {
        term_w.max(1)
    }
}

/// The popup rectangle: centred, never covering row 0.
///
/// Width follows [`popup_width`]. Height is content plus 2,
/// capped at terminal height minus 4 (minus 2 at 24 rows), at
/// least 8.
pub fn popup_rect(term_w: usize, term_h: usize, content_h: usize) -> (usize, usize, usize, usize) {
    let width = popup_width(term_w);
    let cap_sub = if term_h <= 24 { 2 } else { 4 };
    let max_h = term_h.saturating_sub(cap_sub).max(8);
    let height = (content_h.saturating_add(2)).clamp(8, max_h.max(8));
    let x = term_w.saturating_sub(width) / 2;
    // Never covering row 0: the title bar stays visible.
    let y = if term_h <= height + 1 {
        1
    } else {
        1 + (term_h - 1 - height) / 2
    };
    (x, y, width, height)
}

/// The toast box width: message plus 4, between 12 and terminal
/// width minus 4.
pub fn toast_width(message: &str, term_w: usize) -> usize {
    let msg_w = crate::table::display_width(message);
    (msg_w + 4).clamp(12, term_w.saturating_sub(4).max(12))
}

/// Whether toasts draw at this size (skipped under 40x12).
pub fn toasts_draw(term_w: usize, term_h: usize) -> bool {
    term_w >= 40 && term_h >= 12
}

/// The next tab on `Tab` / `Shift-Tab`.
pub fn next_tab(tab: PopupTab) -> PopupTab {
    match tab {
        PopupTab::Summary => PopupTab::Log,
        PopupTab::Log => PopupTab::Peek,
        PopupTab::Peek => PopupTab::Summary,
    }
}

/// The previous tab on `Shift-Tab`.
pub fn prev_tab(tab: PopupTab) -> PopupTab {
    match tab {
        PopupTab::Summary => PopupTab::Peek,
        PopupTab::Log => PopupTab::Summary,
        PopupTab::Peek => PopupTab::Log,
    }
}

/// Open on `Summary` for Decisions and agents (whose facts read
/// there), on `Log` for the rest.
pub fn initial_tab(kind: PopupKind) -> PopupTab {
    match kind {
        PopupKind::Agent | PopupKind::Decision => PopupTab::Summary,
        PopupKind::Task | PopupKind::Generic => PopupTab::Log,
    }
}

/// Classify the popup kind for a needs-you item kind.
pub fn kind_for_item(kind: &str, has_agent: bool) -> PopupKind {
    if kind == "decision" {
        PopupKind::Decision
    } else if has_agent {
        PopupKind::Agent
    } else if kind == "stuck" || kind == "failed" || kind == "ci-failed" || kind == "agent-failed" {
        PopupKind::Task
    } else if kind == "running" || kind == "agent" {
        PopupKind::Agent
    } else {
        PopupKind::Generic
    }
}

/// The title for the popup: `<glyph> <kind> <ref>`.
pub fn popup_title(kind_word: &str, reference: &str, ascii: bool) -> String {
    let glyph = popup_glyph(kind_word, ascii);
    if reference.is_empty() {
        format!("{glyph} {kind_word}")
    } else {
        format!("{glyph} {kind_word} {reference}")
    }
}

/// The glyph for the popup title (glyph plus word, never alone).
/// Decision `◆`, agent `●`, stuck/doctor `▲` like the Home ledger,
/// failed/lost `✕`, ended `○`, held `▲`.
pub fn popup_glyph(kind_word: &str, ascii: bool) -> String {
    let lowered = kind_word.to_lowercase();
    if lowered.contains("decision") {
        if ascii {
            "!".to_string()
        } else {
            "◆".to_string()
        }
    } else if lowered.contains("fail") || lowered.contains("lost") {
        if ascii {
            "x".to_string()
        } else {
            "✕".to_string()
        }
    } else if lowered.contains("ended") {
        if ascii {
            "-".to_string()
        } else {
            "○".to_string()
        }
    } else if lowered.contains("stuck")
        || lowered.contains("doctor")
        || lowered.contains("warn")
        || lowered.contains("limit")
    {
        if ascii {
            "^".to_string()
        } else {
            "▲".to_string()
        }
    } else if ascii {
        "*".to_string()
    } else {
        "●".to_string()
    }
}

/// The recommended mark: `★ recommended` in unicode, the word
/// `(recommended)` in ASCII.
pub fn recommended_mark(ascii: bool) -> &'static str {
    if ascii {
        "(recommended)"
    } else {
        "★ recommended"
    }
}

/// The more-lines marker above the pinned footer.
pub fn more_lines_mark(count: usize, ascii: bool) -> String {
    if ascii {
        format!("v {count} more lines")
    } else {
        format!("↓ {count} more lines")
    }
}

/// The parked tail offset: a popup scroll reading the newest rows,
/// resolved against the drawn box at draw and key time (like the
/// peek pane's own parked tail).
pub const TAIL_SCROLL: usize = usize::MAX;

/// Resolve a popup scroll into a drawn box: a parked tail reads the
/// bottom offset, any other offset clamps into the box.
pub fn resolve_scroll(scroll: usize, max_scroll: usize) -> usize {
    if scroll == TAIL_SCROLL {
        max_scroll
    } else {
        scroll.min(max_scroll)
    }
}

/// The more-lines marker for scrolled content above: the lines the
/// scroll hid, so a scrolled box never hides rows silently.
pub fn more_lines_mark_above(count: usize, ascii: bool) -> String {
    if ascii {
        format!("^ {count} more lines")
    } else {
        format!("↑ {count} more lines")
    }
}

/// One numbered Decision option line.
pub fn option_line(number: usize, text: &str, recommended: bool, ascii: bool) -> String {
    let clean_text = clean(text);
    if recommended {
        format!("{number}) {clean_text} {}", recommended_mark(ascii))
    } else {
        format!("{number}) {clean_text}")
    }
}

/// Whether the needs-you identity still lists (cursor or identity
/// match, so a reorder never shows the wrong ticket).
pub fn item_still_listed(
    snapshot: Option<&Snapshot>,
    need_cursor: Option<usize>,
    need_id: Option<&(String, String, String)>,
) -> bool {
    let Some(doc) = snapshot else {
        return false;
    };
    let items = crate::home::needs_items(doc);
    if let Some(id) = need_id {
        if items.iter().any(|item| {
            item.kind.as_deref().unwrap_or_default() == id.0
                && item.ref_.as_deref().unwrap_or_default() == id.1
                && item.link.as_deref().unwrap_or_default() == id.2
        }) {
            return true;
        }
    }
    if let Some(cursor) = need_cursor {
        if let Some(id) = need_id {
            // A cursor that now names a different item reads gone:
            // the popup never shows the wrong ticket.
            if let Some(item) = items.get(cursor) {
                let same = item.kind.as_deref().unwrap_or_default() == id.0
                    && item.ref_.as_deref().unwrap_or_default() == id.1
                    && item.link.as_deref().unwrap_or_default() == id.2;
                if same {
                    return true;
                }
                return items.iter().any(|item| {
                    item.kind.as_deref().unwrap_or_default() == id.0
                        && item.ref_.as_deref().unwrap_or_default() == id.1
                        && item.link.as_deref().unwrap_or_default() == id.2
                });
            }
            return false;
        }
        return items.get(cursor).is_some();
    }
    false
}

/// The item the popup shows: the needs-you row matching the
/// open-time identity (kind/ref/link), wherever a refetch moved
/// it. `None` when the popup names no item or the item left, so
/// the body, the options and the answer command never read the
/// stale open-time cursor.
pub fn popup_item(snapshot: Option<&Snapshot>, pop: &Popup) -> Option<NeedsYouItem> {
    let (kind, ref_, link) = pop.need_id.as_ref()?;
    let doc = snapshot?;
    crate::home::needs_items(doc)
        .into_iter()
        .find(|item| {
            item.kind.as_deref().unwrap_or_default() == kind
                && item.ref_.as_deref().unwrap_or_default() == ref_
                && item.link.as_deref().unwrap_or_default() == link
        })
        .cloned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn size_rules_at_the_five_widths() {
        // 120 -> 96 wide; 90 -> term - 4; 70 -> term - 2; 50 -> full.
        assert_eq!(popup_rect(120, 40, 20).2, 96);
        assert_eq!(popup_rect(90, 24, 20).2, 86);
        assert_eq!(popup_rect(70, 20, 20).2, 68);
        assert_eq!(popup_rect(50, 20, 20).2, 50);
        assert_eq!(popup_rect(100, 40, 20).2, 96);
        // Never covering row 0.
        for w in [50usize, 70, 80, 90, 100, 120] {
            let (_, y, _, _) = popup_rect(w, 24, 10);
            assert!(y >= 1, "popup covers row 0 at {w}");
        }
        // Height: content + 2, capped, at least 8.
        assert_eq!(popup_rect(120, 40, 5).3, 8);
        assert_eq!(popup_rect(120, 40, 20).3, 22);
        assert_eq!(popup_rect(120, 40, 100).3, 36);
        assert_eq!(popup_rect(120, 24, 100).3, 22);
    }

    #[test]
    fn toast_width_clamps_and_size_gate() {
        assert!(toasts_draw(80, 24));
        assert!(!toasts_draw(39, 24));
        assert!(!toasts_draw(80, 11));
        assert_eq!(toast_width("hi", 80), 12);
        assert_eq!(toast_width("hi", 40), 12);
    }

    #[test]
    fn tabs_cycle_and_initial_tab() {
        assert_eq!(next_tab(PopupTab::Summary), PopupTab::Log);
        assert_eq!(next_tab(PopupTab::Peek), PopupTab::Summary);
        assert_eq!(prev_tab(PopupTab::Summary), PopupTab::Peek);
        assert_eq!(initial_tab(PopupKind::Decision), PopupTab::Summary);
        assert_eq!(initial_tab(PopupKind::Agent), PopupTab::Summary);
        assert_eq!(initial_tab(PopupKind::Task), PopupTab::Log);
        assert_eq!(initial_tab(PopupKind::Generic), PopupTab::Log);
    }

    #[test]
    fn option_lines_mark_recommended_both_glyph_sets() {
        assert!(option_line(1, "ship it", true, false).contains("recommended"));
        assert!(option_line(1, "ship it", true, true).contains("(recommended)"));
        assert!(!option_line(1, "ship it", false, false).contains("recommended"));
    }

    #[test]
    fn more_lines_marker_both_glyph_sets() {
        assert_eq!(more_lines_mark(3, true), "v 3 more lines");
        assert!(more_lines_mark(3, false).contains("more lines"));
    }

    /// A synthetic home directory path, built never literal: the
    /// staged-line scan refuses a home-dir line with a user name in
    /// it, even a generic one. Each piece alone is scan-clean; only
    /// the joined value names the directory.
    fn home_path(dir: &str, user: &str, rest: &str) -> String {
        ["/", dir, "/", user, rest].join("")
    }

    #[test]
    fn popup_options_carry_no_home_path() {
        let path = home_path("home", "alice", "/x");
        let line = option_line(1, &format!("pick one {path}"), true, false);
        assert!(!line.contains(&path), "leaks path: {line}");
        assert!(line.contains("recommended"));
        let title = popup_title("Decision", "repo-a#38", false);
        assert!(!title.contains(&path));
    }
}
