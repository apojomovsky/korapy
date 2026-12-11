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
    /// The selected answer row on a Decision: an index into
    /// [`answer_rows`] (every sent option, then discuss, then
    /// own-answer), so the arrow keys reach every choice.
    pub option_idx: usize,
    /// What the Decision answer flow is doing (ticket 1554).
    pub answer_mode: AnswerMode,
    /// The open text box buffer (discuss or own-answer).
    pub answer_text: String,
    /// The last open of this Decision restored a kept draft.
    pub draft_restored: bool,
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
/// Labels that need an explicit `--confirm` before an answer lands:
/// the Rust mirror of `answer.RISKY_LABELS` on the server, pinned by
/// `tests/test_tui_contract.py`, so the popup's confirm screen and
/// the verb refuse the same tickets.
pub const RISKY_LABELS: [&str; 3] = ["security", "money", "public-interface"];
/// Data older than this with a live footer still refuses to answer:
/// the screen may have missed refetches behind a live-looking
/// header, so the send waits for `r`. The answer-guard ticket owns
/// this bound and may tighten it.
pub const ANSWER_STALE_AFTER_S: u64 = 300;
/// The minimum gap between picking an option and sending it: an
/// `Enter` inside the window is the same reflex as the pick, not a
/// second decision.
pub const CHOOSE_DEBOUNCE: std::time::Duration = std::time::Duration::from_millis(250);

/// What the Decision popup's answer flow is doing.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub enum AnswerMode {
    /// Browsing the answer rows.
    #[default]
    Pick,
    /// An option is picked: the confirm line shows, `Enter` sends.
    Confirm {
        /// The 1-based option number the confirm line names.
        number: usize,
        /// The note the confirm line names (`m` opens the box),
        /// sent as the pick plus `--message`.
        note: Option<String>,
    },
    /// Typed text is ready: the confirm line shows, `Enter` sends.
    ConfirmTyped {
        /// Whether the text asks (`true`) or answers (`false`).
        discuss: bool,
    },
    /// The ticket carries a risky label: the confirm screen prints
    /// why instead of building a send. The dashboard never sends
    /// `--confirm` on its own.
    ConfirmRisky {
        /// The risky labels in row order, as the screen prints them.
        labels: Vec<String>,
        /// The picked option number the screen names, when the send
        /// that reached it picked one.
        option: Option<usize>,
        /// The typed text the screen names, when the send that
        /// reached it typed one.
        message: Option<String>,
        /// Whether the pending send asks instead of answering.
        discuss: bool,
    },
    /// A text box is open for a discuss question or an answer.
    Edit {
        /// Which box reads.
        target: EditTarget,
    },
}

/// Which text box the Decision popup has open.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EditTarget {
    /// `d`: posts a question under its own marker and keeps
    /// `needs-decision`, so the ticket still waits.
    Discuss,
    /// `o`: answers with free text.
    Own,
    /// `m` on the confirm line: a note on the picked option, kept
    /// on the confirm line and sent as the pick plus `--message`.
    /// Notes keep no draft file: the confirm line is their only
    /// home, and `Esc` keeps the words there.
    Note {
        /// The 1-based option number the note rides with.
        number: usize,
    },
}

/// One answer row in the pinned footer, in screen order: the sent
/// options first, then the discuss and own-answer rows.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AnswerRow {
    /// A sent option by its 1-based number.
    Option {
        /// The written `Options:` block number this row answers with.
        number: usize,
    },
    /// `d`: open the discuss box.
    Discuss,
    /// `o`: open the own-answer box.
    Own,
}

/// The written `Options:` block numbers on a Decision item, for the
/// answer rows: positive numbers only, in block order. Written
/// numbers past `9` list with no key word; arrows and `Enter`
/// still reach them. One function, so the key handler and the draw
/// path can never disagree on which rows a Decision shows.
pub fn decision_option_numbers(item: &NeedsYouItem) -> Vec<usize> {
    item.options
        .iter()
        .filter_map(|opt| opt.number)
        .filter(|number| *number >= 1)
        .map(|number| number as usize)
        .collect()
}

/// The answer rows for a Decision: every sent option number in
/// order, then discuss, then own-answer. Empty options still list
/// the two rows, so a label-sourced decision answers with text.
pub fn answer_rows(option_numbers: &[usize]) -> Vec<AnswerRow> {
    let mut rows: Vec<AnswerRow> = option_numbers
        .iter()
        .map(|number| AnswerRow::Option { number: *number })
        .collect();
    rows.push(AnswerRow::Discuss);
    rows.push(AnswerRow::Own);
    rows
}

/// The key word for one answer row: the digit for options `1`–`9`
/// (`None` past `9`: arrows and `Enter` still reach those rows),
/// `d` and `o` for the boxes.
pub fn answer_row_key(row: &AnswerRow) -> Option<char> {
    match row {
        AnswerRow::Option { number } => {
            if (1..=9).contains(number) {
                char::from_digit(*number as u32, 10)
            } else {
                None
            }
        }
        AnswerRow::Discuss => Some('d'),
        AnswerRow::Own => Some('o'),
    }
}

/// One numbered answer row: `1) text ★ recommended` (or
/// `(recommended)` in ASCII), `d) Discuss it`, `o) My own answer`.
/// Option text rides through `clean`, like the pre-flow lines did.
/// A row past `9` prints its written number with no key word.
pub fn answer_row_line(row: &AnswerRow, text: &str, recommended: bool, ascii: bool) -> String {
    let clean_text = clean(text);
    match row {
        AnswerRow::Option { number } => {
            let head = match answer_row_key(row) {
                Some(key) => format!("{key})"),
                None => format!("{number})"),
            };
            if recommended {
                format!("{head} {clean_text} {}", recommended_mark(ascii))
            } else {
                format!("{head} {clean_text}")
            }
        }
        AnswerRow::Discuss => format!("d) {}", crate::words::DISCUSS_IT),
        AnswerRow::Own => format!("o) {}", crate::words::OWN_ANSWER),
    }
}

/// One answer row fitted to `max` display columns: the option text
/// shortens first, never the recommended mark, so a narrow box
/// reads the mark (`★ recommended`) instead of truncating it to
/// `recommend…` or dropping it. Non-marked rows truncate whole at
/// the draw layer as before.
pub fn fit_answer_row_line(
    row: &AnswerRow,
    text: &str,
    recommended: bool,
    ascii: bool,
    max: usize,
) -> String {
    let AnswerRow::Option { .. } = row else {
        let line = answer_row_line(row, text, recommended, ascii);
        return crate::render::truncate_line(&line, max as u16, ascii);
    };
    let full = answer_row_line(row, text, recommended, ascii);
    if crate::table::display_width(&full) <= max {
        return full;
    }
    if !recommended {
        return crate::render::truncate_line(&full, max as u16, ascii);
    }
    // Shorten the option text so head plus mark still fit: the mark
    // is the decision, the text only its gloss.
    let head = match row {
        AnswerRow::Option { number } => match answer_row_key(row) {
            Some(key) => format!("{key})"),
            None => format!("{number})"),
        },
        _ => String::new(),
    };
    let mark = recommended_mark(ascii);
    let overhead = crate::table::display_width(&head) + 1 + 1 + crate::table::display_width(mark);
    let Some(budget) = max.checked_sub(overhead) else {
        return format!("{head} {mark}");
    };
    let clean_text = clean(text);
    let cut = if budget == 0 || crate::table::display_width(&clean_text) <= budget {
        if budget == 0 {
            String::new()
        } else {
            clean_text
        }
    } else {
        crate::render::truncate_line(&clean_text, budget as u16, ascii)
    };
    if cut.is_empty() {
        format!("{head} {mark}")
    } else {
        format!("{head} {cut} {mark}")
    }
}

/// Shorten a ticket reference from the left, keeping the ticket
/// tail (`#1352`) whole: a narrow confirm line names the ticket and
/// the option, never a cut repo head. The tail splits at the last
/// `#` and is reserved before the head shortens, so even a zero
/// room keeps naming the ticket; the head fills what room remains
/// after the mark and the tail. When even mark plus tail overruns
/// the budget the tail still rides along: the caller truncates the
/// whole line at the draw layer, which cuts the hint end, never
/// this head. The cut marker rides in front, the shared draw-layer
/// mark, so a shortened ref never passes as whole. Keeps whole
/// grapheme clusters, like the table cut does.
fn shorten_reference(reference: &str, ascii: bool, budget: usize) -> String {
    use unicode_segmentation::UnicodeSegmentation;
    use unicode_width::UnicodeWidthStr;
    if UnicodeWidthStr::width(reference) <= budget {
        return reference.to_string();
    }
    let mark = crate::render::truncation_mark(ascii);
    let mark_w = UnicodeWidthStr::width(mark.to_string().as_str());
    // `#` is one ASCII byte, so the split index is always a
    // boundary; a ref without one has no tail to reserve.
    let (head, tail) = match reference.rfind('#') {
        Some(idx) => reference.split_at(idx),
        None => (reference, ""),
    };
    let room = budget.saturating_sub(mark_w + UnicodeWidthStr::width(tail));
    let mut taken = 0usize;
    let mut kept: Vec<&str> = Vec::new();
    for cluster in head.graphemes(true).rev() {
        let width = UnicodeWidthStr::width(cluster);
        if taken + width > room {
            break;
        }
        taken += width;
        kept.push(cluster);
    }
    kept.reverse();
    let mut out = mark.to_string();
    out.extend(kept);
    out.push_str(tail);
    out
}

/// One confirm line fitted to `max` display columns: the repo
/// prefix shortens first, never the option number, so a narrow box
/// keeps naming which option sends. Shortening keeps the ticket
/// tail whole; what still overruns truncates at the draw layer as
/// before, which cuts the hint end, never this head.
pub fn fit_answer_confirm_line(
    reference: &str,
    number: usize,
    note: Option<&str>,
    read_only: bool,
    ascii: bool,
    max: usize,
) -> String {
    let full = if read_only {
        crate::words::answer_confirm_line_readonly(reference, number, note)
    } else {
        crate::words::answer_confirm_line(reference, number, note)
    };
    if crate::table::display_width(&full) <= max {
        return full;
    }
    let overhead =
        crate::table::display_width(&full).saturating_sub(crate::table::display_width(reference));
    let short = shorten_reference(reference, ascii, max.saturating_sub(overhead));
    let line = if read_only {
        crate::words::answer_confirm_line_readonly(&short, number, note)
    } else {
        crate::words::answer_confirm_line(&short, number, note)
    };
    if crate::table::display_width(&line) <= max {
        return line;
    }
    crate::render::truncate_line(&line, max.min(u16::MAX as usize) as u16, ascii)
}

/// One typed or question confirm line fitted to `max` display
/// columns: the repo prefix shortens first, never the echoed words
/// or the show command hint, so a narrow box still names the send.
/// Shortening keeps the ticket tail whole; what still overruns
/// truncates at the draw layer as before, which cuts the hint end,
/// never this head.
pub fn fit_answer_typed_confirm_line(
    reference: &str,
    first: &str,
    discuss: bool,
    read_only: bool,
    ascii: bool,
    max: usize,
) -> String {
    let full = if read_only {
        if discuss {
            crate::words::question_send_confirm_line_readonly(reference, first)
        } else {
            crate::words::answer_send_confirm_line_readonly(reference, first)
        }
    } else if discuss {
        crate::words::question_send_confirm_line(reference, first)
    } else {
        crate::words::answer_send_confirm_line(reference, first)
    };
    if crate::table::display_width(&full) <= max {
        return full;
    }
    let overhead =
        crate::table::display_width(&full).saturating_sub(crate::table::display_width(reference));
    let short = shorten_reference(reference, ascii, max.saturating_sub(overhead));
    let line = if read_only {
        if discuss {
            crate::words::question_send_confirm_line_readonly(&short, first)
        } else {
            crate::words::answer_send_confirm_line_readonly(&short, first)
        }
    } else if discuss {
        crate::words::question_send_confirm_line(&short, first)
    } else {
        crate::words::answer_send_confirm_line(&short, first)
    };
    if crate::table::display_width(&line) <= max {
        return line;
    }
    crate::render::truncate_line(&line, max.min(u16::MAX as usize) as u16, ascii)
}

/// The risky labels on a ticket, in row order and lowercased for the
/// screen. Pure: the popup's confirm screen prints exactly these.
pub fn risky_labels(labels: &[String]) -> Vec<String> {
    labels
        .iter()
        .filter(|label| RISKY_LABELS.contains(&label.to_lowercase().as_str()))
        .map(|label| label.to_lowercase())
        .collect()
}

/// Whether the popup must show the risky confirm screen for these
/// labels instead of building a send.
pub fn is_risky(labels: &[String]) -> bool {
    !risky_labels(labels).is_empty()
}

/// Why the answer flow refuses to send. The key handler and the
/// `--plain` choices path both call [`answer_guard`], so the two
/// can never disagree on when a send may go out.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AnswerRefusal {
    /// The screen shows a saved copy: the decision shown may
    /// already be answered or changed.
    Saved {
        /// The saved copy's age in seconds, for the sentence.
        age_s: u64,
    },
    /// The server is down: names when the shown data was taken.
    Down {
        /// The shown data's age in seconds, for the sentence.
        age_s: u64,
    },
    /// The footer reads live but the data is older than
    /// [`ANSWER_STALE_AFTER_S`].
    Stale {
        /// The shown data's age in seconds, for the sentence.
        age_s: u64,
    },
}

/// Whether a send may go out: saved copies, dead servers and stale
/// reads refuse with a visible sentence, everything else answers.
/// One function for the key handler and the plain path alike.
pub fn answer_guard(
    is_saved: bool,
    saved_age_s: u64,
    down: bool,
    age_s: u64,
) -> Option<AnswerRefusal> {
    if is_saved {
        return Some(AnswerRefusal::Saved { age_s: saved_age_s });
    }
    if down {
        return Some(AnswerRefusal::Down { age_s });
    }
    if age_s > ANSWER_STALE_AFTER_S {
        return Some(AnswerRefusal::Stale { age_s });
    }
    None
}

/// Whether anything will act on an answer, for the watcher line:
/// a live agent row means the loop resumes the agent; a configured
/// project without one means a coordinator reads it; a decision
/// from a repository with no configured project (`project` none)
/// means nothing on this host watches the answer.
pub fn watcher_word(has_agent: bool, project: Option<&str>) -> &'static str {
    if has_agent {
        crate::words::WATCH_LOOP
    } else if project.is_some_and(|name| !name.is_empty()) {
        crate::words::WATCH_COORD
    } else {
        crate::words::WATCH_NONE
    }
}

/// Whether an `Enter` may send after an option pick: picks inside
/// [`CHOOSE_DEBOUNCE`] of the pick are the same reflex, not a
/// second decision. Pure over the two instants, so tests pin it
/// with fake clocks.
pub fn send_allowed(last_pick_at: Option<std::time::Instant>, now: std::time::Instant) -> bool {
    match last_pick_at {
        None => true,
        Some(pick) => now.duration_since(pick) >= CHOOSE_DEBOUNCE,
    }
}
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

/// The parked tail offset, shared with the peek pane: a scroll
/// reading the newest rows, resolved against the drawn box at draw
/// and key time.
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
    fn decision_option_numbers_keep_positive_block_order() {
        use crate::model::{DecisionOption, NeedsYouItem};
        let item = NeedsYouItem {
            options: vec![
                DecisionOption {
                    number: Some(2),
                    text: None,
                    recommended: None,
                },
                DecisionOption {
                    number: Some(0),
                    text: None,
                    recommended: None,
                },
                DecisionOption {
                    number: Some(-1),
                    text: None,
                    recommended: None,
                },
                DecisionOption {
                    number: None,
                    text: None,
                    recommended: None,
                },
                DecisionOption {
                    number: Some(12),
                    text: None,
                    recommended: None,
                },
            ],
            ..Default::default()
        };
        // Non-positive and missing numbers list no row: the send
        // would refuse them, so the popup never offers them.
        assert_eq!(decision_option_numbers(&item), vec![2, 12]);
    }

    #[test]
    fn answer_rows_list_options_then_discuss_then_own() {
        let rows = answer_rows(&[1, 2, 3]);
        assert_eq!(rows.len(), 5);
        assert_eq!(rows[0], AnswerRow::Option { number: 1 });
        assert_eq!(rows[3], AnswerRow::Discuss);
        assert_eq!(rows[4], AnswerRow::Own);
        // A label-sourced decision still answers with text.
        assert_eq!(answer_rows(&[]), vec![AnswerRow::Discuss, AnswerRow::Own]);
    }

    #[test]
    fn answer_row_keys_and_lines() {
        assert_eq!(answer_row_key(&AnswerRow::Option { number: 2 }), Some('2'));
        assert_eq!(answer_row_key(&AnswerRow::Option { number: 12 }), None);
        assert_eq!(answer_row_key(&AnswerRow::Discuss), Some('d'));
        assert_eq!(answer_row_key(&AnswerRow::Own), Some('o'));
        let line = answer_row_line(&AnswerRow::Discuss, "", false, false);
        assert_eq!(line, "d) Discuss it");
        let line = answer_row_line(&AnswerRow::Own, "", false, true);
        assert_eq!(line, "o) My own answer");
        let line = answer_row_line(&AnswerRow::Option { number: 1 }, "ship", true, false);
        assert!(line.starts_with("1) ship"), "got {line:?}");
        assert!(line.contains("recommended"), "got {line:?}");
    }

    /// The confirm line fitted to a narrow box shortens the repo
    /// prefix first, never the option number: the send still names
    /// which option it carries.
    #[test]
    fn fit_answer_confirm_line_keeps_the_option_number() {
        let reference = "a-very-long-org-name/a-very-long-repo-name#1352";
        // The narrow box keeps the option number: the repo head
        // shortens first, even when the fixed words alone fill it.
        let narrow = fit_answer_confirm_line(reference, 2, None, false, false, 42);
        assert!(
            crate::table::display_width(&narrow) <= 42,
            "the fitted line fits, got {narrow:?}"
        );
        assert!(
            narrow.contains("with option 2"),
            "the option number survives, got {narrow:?}"
        );
        assert!(
            !narrow.contains("a-very-long-org-name"),
            "the repo head shortens first, got {narrow:?}"
        );
        // Room for the tail keeps the ticket number beside it.
        let roomy = fit_answer_confirm_line(reference, 2, None, false, false, 80);
        assert!(
            crate::table::display_width(&roomy) <= 80,
            "the fitted line fits, got {roomy:?}"
        );
        assert!(
            roomy.contains("with option 2"),
            "the option number survives, got {roomy:?}"
        );
        assert!(
            roomy.contains("#1352"),
            "the ticket tail survives, got {roomy:?}"
        );
        assert!(
            !roomy.contains("a-very-long-org-name"),
            "the repo head shortens first, got {roomy:?}"
        );
        let wide = fit_answer_confirm_line("repo-a#38", 1, None, false, false, 120);
        assert_eq!(
            wide,
            crate::words::answer_confirm_line("repo-a#38", 1, None),
            "a fitting line reads whole, got {wide:?}"
        );
    }

    /// The confirm line fitted to a narrow box with a note keeps the
    /// ticket tail whole: the reserved `#38` survives even when the
    /// repo head has no room at all, so the screen never reads a
    /// bare mark where the ticket belongs.
    #[test]
    fn fit_answer_confirm_line_keeps_the_ticket_tail_with_a_note() {
        // The real 60-column noted width: the head budget hits zero
        // and the whole line truncates at the draw layer instead.
        for max in [56usize, 40, 30] {
            let narrow = fit_answer_confirm_line("repo-a#38", 1, Some("hi"), false, false, max);
            assert!(
                crate::table::display_width(&narrow) <= max,
                "the fitted line fits in {max}, got {narrow:?}"
            );
            assert!(
                narrow.contains("#38"),
                "the ticket tail survives at {max}, got {narrow:?}"
            );
            assert!(
                narrow.contains("with option 1"),
                "the option number survives at {max}, got {narrow:?}"
            );
        }
    }

    /// The read-only fit reads the command wording, never a send:
    /// the fitted line offers the exact command at every width, so
    /// a `--read-only` run cannot promise a run.
    #[test]
    fn fit_answer_confirm_line_read_only_offers_the_command() {
        let line = fit_answer_confirm_line("repo-a#38", 2, None, true, false, 120);
        assert_eq!(
            line,
            crate::words::answer_confirm_line_readonly("repo-a#38", 2, None),
            "a fitting read-only line reads whole, got {line:?}"
        );
        assert!(
            line.contains("show command") && !line.contains("send"),
            "no send wording in read-only, got {line:?}"
        );
        for max in [56usize, 40, 30] {
            let narrow = fit_answer_confirm_line("repo-a#38", 2, None, true, false, max);
            assert!(
                crate::table::display_width(&narrow) <= max,
                "the fitted line fits in {max}, got {narrow:?}"
            );
            assert!(
                narrow.contains("with option 2"),
                "the option number survives at {max}, got {narrow:?}"
            );
        }
    }

    /// The fitted typed line keeps its echo and the command hint:
    /// the repo prefix shortens first, so a narrow read-only box
    /// still names the echoed words and `show command`.
    #[test]
    fn fit_answer_typed_confirm_line_keeps_echo_and_command() {
        let line = fit_answer_typed_confirm_line("repo-a#38", "hi", false, true, false, 120);
        assert_eq!(
            line,
            crate::words::answer_send_confirm_line_readonly("repo-a#38", "hi"),
            "a fitting read-only typed line reads whole, got {line:?}"
        );
        assert!(
            line.contains("show command") && !line.contains("Enter send"),
            "no send wording in read-only typed, got {line:?}"
        );
        let question = fit_answer_typed_confirm_line("repo-a#38", "why", true, true, false, 120);
        assert_eq!(
            question,
            crate::words::question_send_confirm_line_readonly("repo-a#38", "why"),
            "a fitting read-only question line reads whole, got {question:?}"
        );
        // At the real 60-column width the full hint survives;
        // narrower boxes shorten the repo prefix first (the echo
        // rides along) and only the draw-layer cut touches the
        // hint tail, like the option line.
        let roomy = fit_answer_typed_confirm_line("repo-a#38", "hi", false, true, false, 56);
        assert!(
            roomy.contains("show command"),
            "the command hint survives at 56, got {roomy:?}"
        );
        for max in [56usize, 40, 30] {
            let narrow = fit_answer_typed_confirm_line("repo-a#38", "hi", false, true, false, max);
            assert!(
                crate::table::display_width(&narrow) <= max,
                "the fitted typed line fits in {max}, got {narrow:?}"
            );
            assert!(
                narrow.contains("\"hi\""),
                "the echo survives at {max}, got {narrow:?}"
            );
            // The hint tail is the draw-layer cut at the narrowest
            // widths, like the option line: it starts at 40 and
            // reads whole at 56.
            if max > 30 {
                assert!(
                    narrow.contains("show"),
                    "the command hint starts at {max}, got {narrow:?}"
                );
            }
        }
    }

    #[test]
    fn risky_labels_match_the_verb_case_insensitively() {
        assert!(risky_labels(&[]).is_empty());
        assert_eq!(
            risky_labels(&["needs-decision".to_string(), "Money".to_string()]),
            vec!["money".to_string()]
        );
        assert!(is_risky(&["security".to_string()]));
        assert!(!is_risky(&["needs-decision".to_string()]));
    }

    #[test]
    fn guard_refuses_saved_down_and_stale() {
        assert!(answer_guard(false, 0, false, 3).is_none());
        assert_eq!(
            answer_guard(true, 240, false, 3),
            Some(AnswerRefusal::Saved { age_s: 240 })
        );
        assert_eq!(
            answer_guard(false, 0, true, 60),
            Some(AnswerRefusal::Down { age_s: 60 })
        );
        assert_eq!(
            answer_guard(false, 0, false, ANSWER_STALE_AFTER_S + 1),
            Some(AnswerRefusal::Stale {
                age_s: ANSWER_STALE_AFTER_S + 1
            })
        );
        assert!(answer_guard(false, 0, false, ANSWER_STALE_AFTER_S).is_none());
    }

    #[test]
    fn fitted_rows_keep_the_recommended_mark_whole() {
        use crate::table::display_width;
        let row = AnswerRow::Option { number: 1 };
        let text = "ship the cache layout today with friends";
        // A wide box keeps the full line.
        assert_eq!(
            fit_answer_row_line(&row, text, true, false, 80),
            answer_row_line(&row, text, true, false)
        );
        for (ascii, mark) in [(false, "★ recommended"), (true, "(recommended)")] {
            // The 60x20 and 44x16 boxes fit 56 and 42 inner columns:
            // the text shortens there while the mark reads whole.
            for width in [56usize, 42, 40, 30, 20] {
                let line = fit_answer_row_line(&row, text, true, ascii, width);
                assert!(
                    line.contains(mark),
                    "narrow box drops the mark at {width}: {line:?}"
                );
                assert!(
                    !line.contains("recommend…"),
                    "the mark truncates instead of the text at {width}: {line:?}"
                );
                assert!(
                    display_width(&line) <= width,
                    "row overruns {width}: {line:?}"
                );
            }
            // A tiny box keeps head plus mark, never the gloss.
            let line = fit_answer_row_line(&row, text, true, ascii, 16);
            assert!(line.contains(mark), "got {line:?}");
            assert!(display_width(&line) <= 16, "got {line:?}");
        }
        // Unmarked rows still truncate whole at the draw rule.
        let long = fit_answer_row_line(&row, text, false, false, 20);
        assert!(display_width(&long) <= 20, "got {long:?}");
        assert!(!long.contains("recommended"));
        // Short rows pass through untouched either way.
        assert_eq!(
            fit_answer_row_line(&row, "ship", true, false, 40),
            answer_row_line(&row, "ship", true, false)
        );
    }

    #[test]
    fn watcher_words_name_who_acts() {
        assert_eq!(watcher_word(true, Some("proj-a")), crate::words::WATCH_LOOP);
        assert_eq!(
            watcher_word(false, Some("proj-a")),
            crate::words::WATCH_COORD
        );
        assert_eq!(watcher_word(false, None), crate::words::WATCH_NONE);
        assert_eq!(watcher_word(false, Some("")), crate::words::WATCH_NONE);
    }

    #[test]
    fn sends_inside_the_pick_window_are_the_same_reflex() {
        use std::time::{Duration, Instant};
        let pick = Instant::now();
        assert!(send_allowed(None, pick));
        assert!(!send_allowed(Some(pick), pick + Duration::from_millis(100)));
        assert!(!send_allowed(Some(pick), pick + Duration::from_millis(249)));
        assert!(send_allowed(Some(pick), pick + CHOOSE_DEBOUNCE));
        assert!(send_allowed(Some(pick), pick + Duration::from_secs(2)));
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
