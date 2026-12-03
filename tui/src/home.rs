//! The Home slot: verdict, needs-you, running now, motions, focus, help.
//!
//! T2 owns the Home rows, the full motion set, pane focus, the `za`
//! fold, the `gn`/`ga`/`gp` jumps and the `?` help overlay. Every
//! builder here formats only what the snapshot sent: the verdict
//! sentence verbatim, the server-sent status word per row, ages as
//! `now` minus a sent timestamp. The hint bar and the help overlay
//! both come from the one key table, so they can never disagree.

use crate::app::Effect;
use crate::keys::{help_text, hint_bar, Action};
use crate::layout::{breakpoint, Pane};
use crate::model::{AgentRow, NeedsYouItem, Section, Snapshot};
use crate::words;

/// The Home pane state: focus, the ended-rows fold, the needs-you
/// cursor, the help overlay and the viewport height motions use.
#[derive(Debug, Clone)]
pub struct HomeState {
    /// Whether ended rows fold into one line (`za` unfolds them).
    pub fold_ended: bool,
    /// Which pane holds focus.
    pub focus: Pane,
    /// The needs-you cursor, an index into the sent item order.
    pub need_cursor: usize,
    /// The viewport height a half-screen motion covers, mirrored
    /// from the terminal size through `Event::Resize`.
    pub view_height: usize,
    /// Whether the `?` help overlay is open.
    pub show_help: bool,
}

impl Default for HomeState {
    fn default() -> Self {
        HomeState {
            fold_ended: true,
            focus: Pane::NeedsYou,
            need_cursor: 0,
            view_height: 20,
            show_help: false,
        }
    }
}

/// The status word for one agent row: the server-sent word
/// verbatim when the row names one (even a word the glyph table
/// never saw, which then renders as bare text with no borrowed
/// glyph), else `unknown` with no reading. A missing or empty
/// status reads `unknown`, never a guess.
pub fn row_status(row: &AgentRow) -> &str {
    match row.status.as_deref() {
        Some(word) if !word.is_empty() => word,
        _ => "unknown",
    }
}

/// The needs-you items in the order sent. A kind the words table
/// never saw still renders under its raw kind text (even an empty
/// one), so a new server kind never vanishes silently.
pub fn needs_items(snapshot: &Snapshot) -> Vec<&NeedsYouItem> {
    match &snapshot.needs_you {
        Some(Section::Data(needs)) => needs.items.iter().collect(),
        _ => Vec::new(),
    }
}

/// The agent rows in snapshot order, with ended rows folded into one
/// line while `fold_ended` holds. Snapshot order is the urgency
/// order: the TUI never re-sorts, so the default view never
/// disagrees with the snapshot.
pub fn agent_rows(snapshot: &Snapshot, fold_ended: bool) -> Vec<&AgentRow> {
    match &snapshot.agents {
        Some(Section::Data(rows)) => rows
            .iter()
            .filter(|row| !fold_ended || row_status(row) != "ended")
            .collect(),
        _ => Vec::new(),
    }
}

/// How many ended rows the fold hides.
pub fn ended_count(snapshot: &Snapshot) -> usize {
    match &snapshot.agents {
        Some(Section::Data(rows)) => rows.iter().filter(|row| row_status(row) == "ended").count(),
        _ => 0,
    }
}

/// The visible agent ids in row order: selection keys on these, so a
/// worker and a reviewer on one ticket stay two rows.
pub fn visible_ids(snapshot: &Snapshot, fold_ended: bool) -> Vec<String> {
    agent_rows(snapshot, fold_ended)
        .iter()
        .filter_map(|row| row.id.clone())
        .filter(|id| !id.is_empty())
        .collect()
}

/// Clamp the selection and the needs-you cursor to what the snapshot
/// shows: a selected id that is still visible survives a refetch,
/// anything else falls back to the first visible row, and the cursor
/// stays inside the sent item order.
pub fn ensure_selection(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
) {
    let Some(doc) = snapshot else {
        *selected = None;
        state.need_cursor = 0;
        return;
    };
    let ids = visible_ids(doc, state.fold_ended);
    let keep = selected
        .as_deref()
        .is_some_and(|id| ids.iter().any(|v| v == id));
    if !keep {
        *selected = ids.first().cloned();
    }
    let len = needs_items(doc).len();
    state.need_cursor = if len == 0 {
        0
    } else {
        state.need_cursor.min(len - 1)
    };
}

/// The loop chip from the snapshot's own records, mirroring the
/// web's `loopChip`: paused reads paused, else the plan countdown in
/// whole minutes, else no chip. Limits chips arrive with T4.
pub fn loop_chip(snapshot: &Snapshot) -> Option<String> {
    if let Some(holds) = &snapshot.holds {
        let loop_state = &holds.loop_state;
        if loop_state.paused == Some(true) || loop_state.frozen == Some(true) {
            return Some(words::LOOP_PAUSED.to_string());
        }
    }
    if let Some(Section::Data(drive)) = snapshot.drive.as_ref() {
        if drive.get("paused").and_then(|v| v.as_bool()) == Some(true) {
            return Some(words::LOOP_PAUSED.to_string());
        }
    }
    if let Some(plan) = snapshot.plan.as_ref() {
        if let Some(next_s) = plan.next_pass_in_s {
            if next_s.is_finite() {
                let mins = (next_s / 60.0).round().max(1.0) as u64;
                return Some(format!("{}{} min", words::LOOP_RUNNING_PREFIX, mins));
            }
        }
    }
    None
}

/// The error-capable sections (the `snapshot.ERROR_SECTIONS` set):
/// one data-problem line per unreadable source behind the verdict
/// and limits cards.
const PROBLEM_ORDER: [&str; 9] = [
    "agents",
    "tickets",
    "needs_you",
    "quota",
    "capacity",
    "resources",
    "disk",
    "drive",
    "projects",
];

/// One data-problem line per unreadable section, never hidden.
pub fn data_problems(snapshot: &Snapshot) -> Vec<String> {
    PROBLEM_ORDER
        .iter()
        .filter(|name| snapshot.section_is_error(name))
        .map(|name| words::data_problem_line(name))
        .collect()
}

/// An age from a sent timestamp against the snapshot's own `now`,
/// mirroring the web's `formatAge`: `just now`, `Ns ago`, `Nm ago`,
/// `Nh ago`, `Nd ago`, or `not reported` with no reading.
pub fn format_age(since: Option<f64>, now: Option<f64>) -> String {
    let (Some(stamp), Some(at)) = (since, now) else {
        return words::NOT_REPORTED.to_string();
    };
    if !stamp.is_finite() || !at.is_finite() {
        return words::NOT_REPORTED.to_string();
    }
    let secs = (at - stamp).max(0.0).round() as u64;
    if secs < 5 {
        words::JUST_NOW.to_string()
    } else if secs < 60 {
        words::age_phrase(secs, words::AGE_SECONDS)
    } else if secs / 60 < 60 {
        words::age_phrase(secs / 60, words::AGE_MINUTES)
    } else if secs / 3600 < 48 {
        words::age_phrase(secs / 3600, words::AGE_HOURS)
    } else {
        words::age_phrase(secs / 86_400, words::AGE_DAYS)
    }
}

/// A run time from a sent start against the snapshot's own `now`,
/// mirroring the web's `formatDuration`: `just now`, `Ns`, `Nm`,
/// `Nh`, `Nd`, or `not reported` with no reading.
pub fn format_duration(start: Option<f64>, now: Option<f64>) -> String {
    let (Some(first), Some(at)) = (start, now) else {
        return words::NOT_REPORTED.to_string();
    };
    if !first.is_finite() || !at.is_finite() {
        return words::NOT_REPORTED.to_string();
    }
    let secs = (at - first).max(0.0).round() as u64;
    if secs < 5 {
        words::JUST_NOW.to_string()
    } else if secs < 60 {
        words::duration_phrase(secs, words::AGE_SECONDS)
    } else if secs / 60 < 60 {
        words::duration_phrase(secs / 60, words::AGE_MINUTES)
    } else if secs / 3600 < 48 {
        words::duration_phrase(secs / 3600, words::AGE_HOURS)
    } else {
        words::duration_phrase(secs / 86_400, words::AGE_DAYS)
    }
}

/// The ticket ref for one agent row, or `no ticket` with no reading.
pub fn ticket_ref(row: &AgentRow) -> String {
    match (row.repo.as_deref(), row.number) {
        (Some(repo), Some(number)) if !repo.is_empty() => format!("{repo}#{number}"),
        _ => words::NO_TICKET.to_string(),
    }
}

/// The head line for one needs-you item: glyph, kind title in title
/// words, ref, title and age, every part cleaned.
fn need_head(item: &NeedsYouItem, now: Option<f64>, ascii: bool) -> String {
    let kind = item.kind.as_deref().unwrap_or("");
    let title = words::kind_title(kind);
    // The diamond glyph beside the kind title: the glyph never
    // stands alone, and the kind title is the word it stands with.
    let diamond = match crate::glyphs::glyph("needs-you") {
        Some(g) if ascii => g.ascii,
        Some(g) => g.unicode,
        None => '!',
    };
    let reference = crate::render::clean(item.ref_.as_deref().unwrap_or(""));
    let name = crate::render::clean(item.title.as_deref().unwrap_or(""));
    let age = format_age(item.since, now);
    let mut head = format!("{diamond} {title} {reference}");
    if !name.is_empty() && name != reference {
        head.push(' ');
        head.push_str(&name);
    }
    head.push_str(&format!(" ({age})"));
    head
}

/// The Needs-you pane lines over the snapshot's own items. The
/// buffer renderer T5 draws calls this; `home_lines` below is the
/// same content with the rest of the Home screen around it.
pub fn home_needs_block(
    state: &HomeState,
    snapshot: &Snapshot,
    now: Option<f64>,
    ascii: bool,
) -> Vec<String> {
    let items = needs_items(snapshot);
    let mut lines = vec![format!("{} ({})", words::NEEDS_YOU_TITLE, items.len())];
    if snapshot.needs_you.is_none() || snapshot.section_is_error("needs_you") {
        lines.push(words::LIST_FAILED.to_string());
        return lines;
    }
    if items.is_empty() {
        let rest = match &snapshot.needs_you {
            Some(Section::Data(needs)) => needs
                .verdict
                .sentence
                .as_deref()
                .map(words::verdict_rest)
                .unwrap_or("")
                .trim()
                .to_string(),
            _ => String::new(),
        };
        let mut line = words::NOTHING_NEEDS_YOU.to_string();
        if !rest.is_empty() {
            line.push(' ');
            line.push_str(&rest);
        }
        lines.push(line);
        return lines;
    }
    for (index, item) in items.iter().enumerate() {
        let mark = if state.focus == Pane::NeedsYou && index == state.need_cursor {
            "> "
        } else {
            "  "
        };
        lines.push(format!("{mark}{}", need_head(item, now, ascii)));
        let why = crate::render::clean(item.why.as_deref().unwrap_or(""));
        if !why.is_empty() {
            lines.push(format!("    {}{why}", words::WHY_LABEL));
        }
        let task = crate::render::clean(item.do_.as_deref().unwrap_or(""));
        if !task.is_empty() {
            lines.push(format!("    {}{task}", words::DO_LABEL));
        }
    }
    lines
}

/// One Running-now row: glyph plus status word, ticket ref, role and
/// run time, every part cleaned. A worker and a reviewer on one
/// ticket are two rows because each carries its own role.
fn agent_line(row: &AgentRow, now: Option<f64>, ascii: bool, mark: &str) -> String {
    let cell = crate::glyphs::cell(row_status(row), ascii);
    let reference = crate::render::clean(&ticket_ref(row));
    let role = crate::render::clean(row.role.as_deref().unwrap_or(words::ROLE_NOT_RECORDED));
    let run = format_duration(row.started_at, now);
    format!("{mark} {cell} {reference} {role} {run}")
}

/// One Running-now row over two lines for narrow terminals.
fn agent_lines_narrow(row: &AgentRow, now: Option<f64>, ascii: bool, mark: &str) -> Vec<String> {
    let cell = crate::glyphs::cell(row_status(row), ascii);
    let reference = crate::render::clean(&ticket_ref(row));
    let role = crate::render::clean(row.role.as_deref().unwrap_or(words::ROLE_NOT_RECORDED));
    let run = format_duration(row.started_at, now);
    vec![
        format!("{mark} {cell} {reference}"),
        format!("    {role} {run}"),
    ]
}

/// The Running-now pane lines in snapshot order. The buffer
/// renderer T5 draws calls this; `home_lines` below is the same
/// content with the rest of the Home screen around it.
pub fn home_agents_block(
    state: &HomeState,
    snapshot: &Snapshot,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    narrow: bool,
) -> Vec<String> {
    if snapshot.agents.is_none() || snapshot.section_is_error("agents") {
        return vec![
            words::AGENTS_TITLE.to_string(),
            words::AGENTS_FAILED.to_string(),
        ];
    }
    let rows = agent_rows(snapshot, state.fold_ended);
    let mut lines = vec![format!("{} ({})", words::AGENTS_TITLE, rows.len())];
    for row in &rows {
        let mark = if selected.is_some_and(|id| Some(id) == row.id.as_deref()) {
            ">"
        } else {
            " "
        };
        if narrow {
            lines.extend(agent_lines_narrow(row, now, ascii, mark));
        } else {
            lines.push(agent_line(row, now, ascii, mark));
        }
    }
    let hidden = ended_count(snapshot);
    if state.fold_ended && hidden > 0 {
        lines.push(words::ended_line(hidden));
    }
    lines
}

/// The verdict line: the server's sentence verbatim, or the
/// no-reading wording with no sentence to repeat.
pub fn verdict_line(snapshot: Option<&Snapshot>) -> String {
    match snapshot.and_then(|doc| doc.needs_you.as_ref()) {
        Some(Section::Data(needs)) => needs
            .verdict
            .sentence
            .clone()
            .unwrap_or_else(|| words::VERDICT_UNAVAILABLE.to_string()),
        _ => words::VERDICT_UNAVAILABLE.to_string(),
    }
}

/// The chip line: the loop chip in brackets. T4 appends the
/// `limits.verdict[]` chips to this line.
pub fn chip_line(snapshot: &Snapshot) -> Option<String> {
    loop_chip(snapshot).map(|chip| format!("[{chip}]"))
}

/// The title line: the host plus the as-of freshness the ticker
/// keeps, or the no-snapshot wording before the first read.
pub fn title_line(snapshot: Option<&Snapshot>, age_s: u64) -> String {
    match snapshot {
        Some(_) => crate::render::title_for(snapshot, age_s),
        None => words::NO_SNAPSHOT_YET.to_string(),
    }
}

/// Where `Enter` on a needs-you item goes: the first agent row on
/// the item's ticket, the Limits pane for doctor and limit items
/// (which name no ticket of their own), or nowhere with no target.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NeedTarget {
    /// Jump to this agent row first.
    Agent(String),
    /// Doctor and limit items open the Limits pane instead.
    Limits,
    /// No target: stay quiet.
    None,
}

/// Resolve the `Enter` target for the cursor item. The jump lands
/// on a visible row only: a ticket whose rows all fold away (or that
/// names no row at all) stays quiet instead of selecting an
/// invisible row no `>` mark can show. When a worker and a reviewer
/// share one ticket the first visible row in snapshot order wins;
/// selection keys on the id from there.
pub fn need_enter_target(
    snapshot: Option<&Snapshot>,
    cursor: usize,
    fold_ended: bool,
) -> NeedTarget {
    let Some(doc) = snapshot else {
        return NeedTarget::None;
    };
    let items = needs_items(doc);
    let Some(item) = items.get(cursor) else {
        return NeedTarget::None;
    };
    if matches!(item.kind.as_deref(), Some("doctor") | Some("limit-blocked")) {
        return NeedTarget::Limits;
    }
    let Some(reference) = item.ref_.as_deref() else {
        return NeedTarget::None;
    };
    let Some((repo, number)) = reference.split_once('#') else {
        return NeedTarget::None;
    };
    let Ok(number) = number.parse::<u64>() else {
        return NeedTarget::None;
    };
    for row in agent_rows(doc, fold_ended) {
        if row.repo.as_deref() == Some(repo) && row.number == Some(number) {
            if let Some(id) = row.id.clone() {
                if !id.is_empty() {
                    return NeedTarget::Agent(id);
                }
            }
        }
    }
    NeedTarget::None
}

fn focus_next(pane: Pane) -> Pane {
    match pane {
        Pane::NeedsYou => Pane::Agents,
        Pane::Agents => Pane::Peek,
        Pane::Peek => Pane::Limits,
        Pane::Limits => Pane::NeedsYou,
    }
}

fn focus_prev(pane: Pane) -> Pane {
    match pane {
        Pane::NeedsYou => Pane::Limits,
        Pane::Agents => Pane::NeedsYou,
        Pane::Peek => Pane::Agents,
        Pane::Limits => Pane::Peek,
    }
}

/// Move the focused list by `delta` rows, clamped to its ends. The
/// agent selection keys on ids, never row indexes; the needs-you
/// cursor keys on the sent item order. Peek and Limits scrolling
/// belong to their own slots, so motions stay quiet there.
fn step(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    delta: isize,
) {
    let Some(doc) = snapshot else {
        return;
    };
    match state.focus {
        Pane::Agents => {
            let ids = visible_ids(doc, state.fold_ended);
            if ids.is_empty() {
                *selected = None;
                return;
            }
            let at = selected
                .as_deref()
                .and_then(|id| ids.iter().position(|v| v == id))
                .unwrap_or(0);
            let next = (at as isize + delta).clamp(0, ids.len() as isize - 1) as usize;
            *selected = ids.get(next).cloned();
        }
        Pane::NeedsYou => {
            let len = needs_items(doc).len();
            if len == 0 {
                state.need_cursor = 0;
                return;
            }
            state.need_cursor =
                (state.need_cursor as isize + delta).clamp(0, len as isize - 1) as usize;
        }
        Pane::Peek | Pane::Limits => {}
    }
}

/// Jump the focused list to its first or last row.
fn edge(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    last: bool,
) {
    let Some(doc) = snapshot else {
        return;
    };
    match state.focus {
        Pane::Agents => {
            let ids = visible_ids(doc, state.fold_ended);
            if ids.is_empty() {
                *selected = None;
                return;
            }
            *selected = if last {
                ids.last().cloned()
            } else {
                ids.first().cloned()
            };
        }
        Pane::NeedsYou => {
            let len = needs_items(doc).len();
            state.need_cursor = if len == 0 || !last { 0 } else { len - 1 };
        }
        Pane::Peek | Pane::Limits => {}
    }
}

/// Handle one Home-group action. Counts arrive as signed steps from
/// the app layer (`5j` is down five, `5k` up five); every other
/// action spends the pending count by resolving alone.
pub fn on_action(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    action: Action,
) -> Vec<Effect> {
    match action {
        Action::MoveUp => step(state, selected, snapshot, -1),
        Action::MoveDown => step(state, selected, snapshot, 1),
        Action::MoveCount(n) => step(state, selected, snapshot, n as isize),
        Action::FirstRow => edge(state, selected, snapshot, false),
        Action::LastRow => edge(state, selected, snapshot, true),
        Action::HalfDown => {
            let half = (state.view_height / 2).max(1) as isize;
            step(state, selected, snapshot, half);
        }
        Action::HalfUp => {
            let half = (state.view_height / 2).max(1) as isize;
            step(state, selected, snapshot, -half);
        }
        Action::FoldEnded => {
            state.fold_ended = !state.fold_ended;
            ensure_selection(state, selected, snapshot);
        }
        Action::FocusNext => state.focus = focus_next(state.focus),
        Action::FocusPrev => state.focus = focus_prev(state.focus),
        Action::JumpNeeds => state.focus = Pane::NeedsYou,
        Action::JumpAgents => state.focus = Pane::Agents,
        Action::JumpPeek => state.focus = Pane::Peek,
        Action::Help => state.show_help = !state.show_help,
        _ => {}
    }
    Vec::new()
}

/// The Home screen lines at a size: title, verdict, chips,
/// data-problem lines, Needs-you, Running-now and the hint bar. The
/// help overlay replaces the panes while open. Both come from the
/// one key table, so the bar and the overlay can never disagree.
#[allow(clippy::too_many_arguments)]
pub fn home_lines(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    width: u16,
    height: u16,
    ascii: bool,
) -> Vec<String> {
    if breakpoint(width, height) == crate::layout::Breakpoint::TooSmall {
        return vec![words::too_small_line(width, height)];
    }
    let mut lines = vec![title_line(snapshot, age_s)];
    if state.show_help {
        lines.extend(help_text().lines().map(str::to_string));
        lines.push(hint_bar());
        return lines;
    }
    let Some(doc) = snapshot else {
        lines.push(words::VERDICT_UNAVAILABLE.to_string());
        lines.push(words::NEEDS_YOU_TITLE.to_string());
        lines.push(words::LIST_FAILED.to_string());
        lines.push(words::AGENTS_TITLE.to_string());
        lines.push(words::AGENTS_FAILED.to_string());
        lines.push(hint_bar());
        return lines;
    };
    let now = doc.fleet_header.as_ref().and_then(|h| h.now);
    lines.push(verdict_line(Some(doc)));
    if let Some(chips) = chip_line(doc) {
        lines.push(chips);
    }
    lines.extend(data_problems(doc));
    let narrow = breakpoint(width, height) == crate::layout::Breakpoint::Narrow;
    lines.extend(home_needs_block(state, doc, now, ascii));
    lines.extend(home_agents_block(state, doc, selected, now, ascii, narrow));
    lines.push(hint_bar());
    lines
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::layout::Pane;
    use std::path::PathBuf;

    fn repo_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf()
    }

    fn fixture_doc() -> Snapshot {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        serde_json::from_str(&text).expect("fixture deserializes")
    }

    fn fixture_now(doc: &Snapshot) -> Option<f64> {
        doc.fleet_header.as_ref().and_then(|h| h.now)
    }

    fn state_on_agents() -> HomeState {
        HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        }
    }

    #[test]
    fn the_verdict_sentence_is_verbatim() {
        let doc = fixture_doc();
        assert_eq!(
            verdict_line(Some(&doc)),
            "7 things need you (2 running, 1 waiting, 1 held)."
        );
    }

    #[test]
    fn a_missing_sentence_reads_as_no_reading() {
        let mut doc = fixture_doc();
        if let Some(Section::Data(needs)) = doc.needs_you.as_mut() {
            needs.verdict.sentence = None;
        }
        assert_eq!(verdict_line(Some(&doc)), words::VERDICT_UNAVAILABLE);
        assert_eq!(verdict_line(None), words::VERDICT_UNAVAILABLE);
    }

    #[test]
    fn agent_rows_keep_snapshot_order_with_ended_folded() {
        let doc = fixture_doc();
        let folded: Vec<_> = agent_rows(&doc, true)
            .iter()
            .filter_map(|row| row.id.clone())
            .collect();
        assert_eq!(folded, vec!["agent-a9", "agent-b2", "agent-a1", "agent-a8"]);
        assert_eq!(ended_count(&doc), 1);
        let open: Vec<_> = agent_rows(&doc, false)
            .iter()
            .filter_map(|row| row.id.clone())
            .collect();
        assert_eq!(
            open,
            vec!["agent-a9", "agent-b2", "agent-a1", "agent-a0", "agent-a8"]
        );
    }

    #[test]
    fn every_status_cell_pairs_its_glyph_and_word() {
        let doc = fixture_doc();
        let now = fixture_now(&doc);
        let mut state = state_on_agents();
        state.fold_ended = false;
        let block = home_agents_block(&state, &doc, None, now, false, false);
        let rows = block.join("\n");
        assert!(
            rows.contains("\u{25cf} running repo-b#7 worker 20m"),
            "got {rows:?}"
        );
        assert!(
            rows.contains("\u{2715} lost repo-a#41 worker 50m"),
            "got {rows:?}"
        );
        assert!(
            rows.contains("\u{2715} failed repo-a#40 worker 1h"),
            "got {rows:?}"
        );
        assert!(
            rows.contains("\u{25cb} ended repo-a#40 worker 1h"),
            "got {rows:?}"
        );
        let ascii = home_agents_block(&state, &doc, None, now, true, false).join("\n");
        assert!(
            ascii.contains("* running repo-b#7 worker 20m"),
            "got {ascii:?}"
        );
        assert!(
            ascii.contains("x lost repo-a#41 worker 50m"),
            "got {ascii:?}"
        );
    }

    #[test]
    fn status_words_read_the_sent_word_verbatim() {
        // The `agents[].status` chain: a fixture value reads
        // through, an unknown word keeps its own text verbatim
        // (never a guess, so a new server word reaches the row
        // instead of vanishing into `unknown`), and a missing
        // field reads `unknown`. The cell keeps an unknown word's
        // own text instead of borrowing a glyph.
        let doc = fixture_doc();
        let rows = agent_rows(&doc, false);
        assert!(!rows.is_empty());
        for row in &rows {
            let sent = row.status.as_deref().unwrap_or("");
            assert!(
                crate::words::AGENT_STATUSES.iter().any(|(s, _)| *s == sent),
                "fixture status {sent:?} is a known word"
            );
            assert_eq!(row_status(row), sent);
        }
        let wild = AgentRow {
            status: Some("paused".to_string()),
            ..Default::default()
        };
        assert_eq!(row_status(&wild), "paused");
        let missing = AgentRow {
            ..Default::default()
        };
        assert_eq!(row_status(&missing), "unknown");
        let empty = AgentRow {
            status: Some(String::new()),
            ..Default::default()
        };
        assert_eq!(row_status(&empty), "unknown");
        for ascii in [false, true] {
            let rendered = crate::home::home_agents_block(
                &state_on_agents(),
                &{
                    let mut doc = fixture_doc();
                    if let Some(crate::model::Section::Data(rows)) = doc.agents.as_mut() {
                        rows.push(AgentRow {
                            id: Some("agent-wild".to_string()),
                            status: Some("paused".to_string()),
                            ..Default::default()
                        });
                    }
                    doc
                },
                None,
                None,
                ascii,
                false,
            )
            .join("\n");
            assert!(
                rendered.contains("paused"),
                "the sent word reaches the row, got {rendered:?}"
            );
        }
        assert_eq!(crate::glyphs::cell("paused", false), "paused");
        assert_eq!(crate::glyphs::cell("paused", true), "paused");
    }

    #[test]
    fn a_missing_status_reads_unknown_never_a_guess() {
        let row = AgentRow {
            id: Some("agent-x".to_string()),
            ..Default::default()
        };
        assert_eq!(row_status(&row), "unknown");
        let wild = AgentRow {
            status: Some("flying".to_string()),
            ..Default::default()
        };
        assert_eq!(row_status(&wild), "flying");
    }

    #[test]
    fn motions_move_the_selection_by_agent_id() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = Some("agent-a9".to_string());
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown);
        assert_eq!(selected.as_deref(), Some("agent-b2"));
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveUp);
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveUp);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a9"),
            "motions clamp at the first row"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::LastRow);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a8"),
            "ended rows stay folded"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::FirstRow);
        assert_eq!(selected.as_deref(), Some("agent-a9"));
    }

    #[test]
    fn counts_and_half_screens_move_by_rows() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = Some("agent-a9".to_string());
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveCount(2));
        assert_eq!(selected.as_deref(), Some("agent-a1"));
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveCount(-2));
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        state.view_height = 4;
        on_action(&mut state, &mut selected, Some(&doc), Action::HalfDown);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a1"),
            "half of 4 rows is two"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::HalfUp);
        assert_eq!(selected.as_deref(), Some("agent-a9"));
    }

    #[test]
    fn motions_follow_the_focused_pane() {
        let doc = fixture_doc();
        let mut state = HomeState::default();
        assert_eq!(state.focus, Pane::NeedsYou);
        let mut selected = Some("agent-a9".to_string());
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown);
        assert_eq!(state.need_cursor, 1, "needs-you moves on its pane");
        assert_eq!(selected.as_deref(), Some("agent-a9"), "agents stay put");
        state.focus = Pane::Peek;
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown);
        assert_eq!(state.need_cursor, 1, "peek scrolling belongs to T3");
    }

    #[test]
    fn tab_cycles_focus_and_jumps_land() {
        let doc = fixture_doc();
        let mut state = HomeState::default();
        let mut selected = None;
        for pane in [Pane::Agents, Pane::Peek, Pane::Limits, Pane::NeedsYou] {
            on_action(&mut state, &mut selected, Some(&doc), Action::FocusNext);
            assert_eq!(state.focus, pane);
        }
        on_action(&mut state, &mut selected, Some(&doc), Action::FocusPrev);
        assert_eq!(state.focus, Pane::Limits);
        on_action(&mut state, &mut selected, Some(&doc), Action::JumpNeeds);
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(&mut state, &mut selected, Some(&doc), Action::JumpAgents);
        assert_eq!(state.focus, Pane::Agents);
        on_action(&mut state, &mut selected, Some(&doc), Action::JumpPeek);
        assert_eq!(state.focus, Pane::Peek);
        on_action(&mut state, &mut selected, Some(&doc), Action::FocusPrev);
        assert_eq!(state.focus, Pane::Agents, "`h` steps focus back");
    }

    #[test]
    fn za_unfolds_and_folds_the_ended_rows() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = None;
        assert!(state.fold_ended);
        let folded = home_agents_block(&state, &doc, None, fixture_now(&doc), false, false);
        assert!(folded.join("\n").contains("1 ended"), "got {folded:?}");
        on_action(&mut state, &mut selected, Some(&doc), Action::FoldEnded);
        let open = home_agents_block(&state, &doc, None, fixture_now(&doc), false, false);
        assert!(open.join("\n").contains("ended repo-a#40"), "got {open:?}");
        assert!(!open.join("\n").contains("1 ended"));
    }

    #[test]
    fn a_refetch_keeps_a_visible_id_and_reclamps_a_gone_one() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = Some("agent-b2".to_string());
        ensure_selection(&mut state, &mut selected, Some(&doc));
        assert_eq!(selected.as_deref(), Some("agent-b2"));
        selected = Some("agent-gone".to_string());
        ensure_selection(&mut state, &mut selected, Some(&doc));
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        selected = Some("agent-a0".to_string());
        ensure_selection(&mut state, &mut selected, Some(&doc));
        assert_eq!(
            selected.as_deref(),
            Some("agent-a9"),
            "a folded ended id falls back to the first visible row"
        );
    }

    #[test]
    fn enter_targets_resolve_through_the_ticket() {
        let doc = fixture_doc();
        let folded = true;
        // Cursor 0 is the decision on repo-a#38: no agent row, no jump.
        assert_eq!(need_enter_target(Some(&doc), 0, folded), NeedTarget::None);
        // Cursor 1 is the lost agent on repo-a#41: jump to its row.
        assert_eq!(
            need_enter_target(Some(&doc), 1, folded),
            NeedTarget::Agent("agent-a9".to_string())
        );
        // Cursor 2 is the failed agent on repo-a#40, which carries
        // two rows: the jump lands on the visible failed row, never
        // the folded-away ended one.
        assert_eq!(
            need_enter_target(Some(&doc), 2, folded),
            NeedTarget::Agent("agent-a8".to_string())
        );
        assert_eq!(
            need_enter_target(Some(&doc), 2, false),
            NeedTarget::Agent("agent-a0".to_string()),
            "unfolded, the first row in snapshot order wins"
        );
        // Cursors 3 and 4 name tickets with no agent row: no jump.
        assert_eq!(need_enter_target(Some(&doc), 3, folded), NeedTarget::None);
        assert_eq!(need_enter_target(Some(&doc), 4, folded), NeedTarget::None);
        // Cursor 5 is limit-blocked and 6 is the doctor finding:
        // both name no ticket of their own and open Limits instead.
        assert_eq!(need_enter_target(Some(&doc), 5, folded), NeedTarget::Limits);
        assert_eq!(need_enter_target(Some(&doc), 6, folded), NeedTarget::Limits);
        assert_eq!(need_enter_target(Some(&doc), 99, folded), NeedTarget::None);
        assert_eq!(need_enter_target(None, 0, folded), NeedTarget::None);
    }

    #[test]
    fn a_worker_and_a_reviewer_on_one_ticket_jump_in_snapshot_order() {
        use crate::model::{NeedsYou, NeedsYouItem};
        let rows = ["worker", "reviewer"]
            .iter()
            .map(|role| AgentRow {
                id: Some(format!("agent-{role}")),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some(role.to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let doc = Snapshot {
            agents: Some(Section::Data(rows)),
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("agent-lost".to_string()),
                    ref_: Some("repo-a#41".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        };
        assert_eq!(
            need_enter_target(Some(&doc), 0, true),
            NeedTarget::Agent("agent-worker".to_string())
        );
    }

    #[test]
    fn a_second_row_sharing_an_id_stays_on_the_first_match() {
        // Selection keys on the agent id, so two rows carrying one
        // id resolve to the first: the rule is pinned here rather
        // than left to guess.
        use crate::model::NeedsYou;
        let rows = ["agent-same", "agent-same"]
            .iter()
            .map(|id| AgentRow {
                id: Some(id.to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let doc = Snapshot {
            agents: Some(Section::Data(rows)),
            needs_you: Some(Section::Data(NeedsYou::default())),
            ..Default::default()
        };
        let mut state = state_on_agents();
        state.fold_ended = false;
        let mut selected = Some("agent-same".to_string());
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown);
        assert_eq!(selected.as_deref(), Some("agent-same"));
        assert_eq!(
            need_enter_target(Some(&doc), 0, false),
            NeedTarget::None,
            "no needs-you item, no jump"
        );
    }

    #[test]
    fn help_comes_from_the_same_key_table_as_the_hint_bar() {
        let doc = fixture_doc();
        let mut state = HomeState::default();
        let mut selected = None;
        on_action(&mut state, &mut selected, Some(&doc), Action::Help);
        assert!(state.show_help);
        let shown = home_lines(&state, Some(&doc), None, 0, 80, 24, false).join("\n");
        assert!(shown.contains("every version 1 key"), "got {shown:?}");
        assert!(shown.contains("refetch"), "got {shown:?}");
        assert!(shown.contains(&hint_bar()));
        on_action(&mut state, &mut selected, Some(&doc), Action::Help);
        assert!(!state.show_help);
    }

    #[test]
    fn the_chip_line_names_the_loop_pause_or_countdown() {
        let doc = fixture_doc();
        assert_eq!(
            loop_chip(&doc),
            Some("Loop running, next pass in 3 min".to_string())
        );
        assert_eq!(
            chip_line(&doc),
            Some("[Loop running, next pass in 3 min]".to_string())
        );
        let mut paused = fixture_doc();
        paused.holds.as_mut().unwrap().loop_state.paused = Some(true);
        assert_eq!(loop_chip(&paused), Some(words::LOOP_PAUSED.to_string()));
        let mut bare = Snapshot::default();
        bare.plan = None;
        bare.holds = None;
        assert_eq!(loop_chip(&bare), None);
        assert_eq!(chip_line(&bare), None);
    }

    #[test]
    fn data_problems_name_each_unreadable_section() {
        let doc = fixture_doc();
        assert!(data_problems(&doc).is_empty());
        let mut broken = fixture_doc();
        broken.agents = Some(Section::Error {
            error: "boom".to_string(),
        });
        broken.needs_you = Some(Section::Error {
            error: "boom".to_string(),
        });
        let lines = data_problems(&broken);
        assert_eq!(lines.len(), 2, "got {lines:?}");
        assert!(lines[0].contains("agents"), "got {lines:?}");
        assert!(lines[1].contains("needs_you"), "got {lines:?}");
        let needs = home_needs_block(&HomeState::default(), &broken, None, false).join("\n");
        assert!(needs.contains(words::LIST_FAILED), "got {needs:?}");
        let agents =
            home_agents_block(&HomeState::default(), &broken, None, None, false, false).join("\n");
        assert!(
            agents.contains(words::AGENTS_FAILED),
            "an agents error reads as the agents fallback, got {agents:?}"
        );
    }

    #[test]
    fn home_lines_pin_the_verdict_order_and_hint_at_both_widths() {
        let doc = fixture_doc();
        for width in [80u16, 120u16] {
            let state = HomeState::default();
            let shown = home_lines(&state, Some(&doc), Some("agent-b2"), 3, width, 24, false);
            let text = shown.join("\n");
            assert!(
                text.contains("7 things need you (2 running, 1 waiting, 1 held)."),
                "width {width}: verdict sentence verbatim, got {text:?}"
            );
            assert!(
                text.contains("data as of 19:42:16, 3 s old"),
                "width {width}: freshness from the snapshot now, got {text:?}"
            );
            // Scope to the Running-now block: the same refs appear
            // in the Needs-you items above it.
            let running = text
                .find(words::AGENTS_TITLE)
                .map(|at| &text[at..])
                .unwrap_or("");
            let positions = ["repo-a#41", "repo-b#7", "repo-a#42", "repo-a#40"]
                .iter()
                .map(|r| running.find(r).unwrap_or(usize::MAX))
                .collect::<Vec<_>>();
            let mut ordered = positions.clone();
            ordered.sort();
            assert_eq!(
                positions, ordered,
                "width {width}: snapshot order, got {text:?}"
            );
            assert!(
                text.contains(&hint_bar()),
                "width {width}: hint bar, got {text:?}"
            );
            assert!(
                text.contains("> \u{25cf} running repo-b#7"),
                "selected row marked, got {text:?}"
            );
        }
    }

    #[test]
    fn narrow_terminals_stack_two_line_rows() {
        let doc = fixture_doc();
        let state = state_on_agents();
        let shown = home_lines(&state, Some(&doc), None, 0, 50, 20, false).join("\n");
        assert!(shown.contains("repo-b#7"), "got {shown:?}");
        assert!(
            shown.contains("  worker 20m"),
            "role and run time ride the second line, got {shown:?}"
        );
    }

    #[test]
    fn under_40x12_names_the_real_size() {
        let doc = fixture_doc();
        let shown = home_lines(&HomeState::default(), Some(&doc), None, 0, 39, 12, false);
        assert_eq!(
            shown,
            vec!["terminal too small: needs 40x12, has 39x12".to_string()]
        );
    }

    #[test]
    fn ages_mirror_the_web_words() {
        let now = Some(1_000_000.0);
        assert_eq!(format_age(None, now), "not reported");
        assert_eq!(format_age(Some(999_999.0), now), "just now");
        assert_eq!(format_age(Some(999_960.0), now), "40s ago");
        assert_eq!(format_age(Some(999_000.0), now), "16m ago");
        assert_eq!(format_age(Some(900_000.0), now), "27h ago");
        assert_eq!(format_age(Some(100_000.0), now), "10d ago");
        assert_eq!(format_duration(None, now), "not reported");
        assert_eq!(format_duration(Some(999_999.0), now), "just now");
        assert_eq!(format_duration(Some(999_960.0), now), "40s");
        assert_eq!(format_duration(Some(999_000.0), now), "16m");
        assert_eq!(format_duration(Some(900_000.0), now), "27h");
        assert_eq!(format_duration(Some(100_000.0), now), "10d");
    }

    #[test]
    fn a_kind_less_item_stays_in_snapshot_order() {
        // The pane shows the items list in order sent: a kind-less
        // item renders under its raw kind instead of vanishing, and
        // the header counts it.
        use crate::model::{NeedsYou, NeedsYouItem};
        let doc = Snapshot {
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![
                    NeedsYouItem {
                        kind: None,
                        ref_: Some("repo-a#1".to_string()),
                        title: Some("First".to_string()),
                        ..Default::default()
                    },
                    NeedsYouItem {
                        kind: Some(String::new()),
                        ref_: Some("repo-a#2".to_string()),
                        title: Some("Second".to_string()),
                        ..Default::default()
                    },
                ],
                ..Default::default()
            })),
            ..Default::default()
        };
        assert_eq!(needs_items(&doc).len(), 2);
        let shown = home_needs_block(&HomeState::default(), &doc, None, false).join("\n");
        assert!(shown.contains("Needs you (2)"), "got {shown:?}");
        assert!(shown.contains("repo-a#1"), "got {shown:?}");
        assert!(shown.contains("repo-a#2"), "got {shown:?}");
    }

    #[test]
    fn the_empty_needs_rest_mirrors_the_web_cut_rule() {
        // Mirrors the web's `sentence.replace(/^Nothing needs you\.?\s*/, "")`.
        assert_eq!(
            words::verdict_rest("Nothing needs you. (2 running)"),
            "(2 running)"
        );
        assert_eq!(
            words::verdict_rest("Nothing needs you (2 running)"),
            "(2 running)"
        );
        assert_eq!(words::verdict_rest("Nothing needs you."), "");
        assert_eq!(
            words::verdict_rest("7 things need you (1 running)."),
            "7 things need you (1 running)."
        );
        assert_eq!(
            words::verdict_rest("  degraded  "),
            "  degraded  ",
            "a sentence without the lead stays verbatim, spaces included"
        );
    }

    #[test]
    fn an_empty_fleet_reads_calm_not_blank() {
        let mut doc = fixture_doc();
        if let Some(Section::Data(needs)) = doc.needs_you.as_mut() {
            needs.items.clear();
        }
        let shown =
            home_needs_block(&HomeState::default(), &doc, fixture_now(&doc), false).join("\n");
        assert!(shown.contains("Nothing needs you."), "got {shown:?}");
        assert!(
            shown.contains("(2 running, 1 waiting, 1 held)"),
            "the rest of the sentence stays, got {shown:?}"
        );
    }

    #[test]
    fn control_bytes_never_reach_a_home_line() {
        let mut doc = fixture_doc();
        if let Some(Section::Data(needs)) = doc.needs_you.as_mut() {
            if let Some(first) = needs.items.first_mut() {
                first.why = Some("pick\x1boption\x07".to_string());
            }
        }
        let shown =
            home_lines(&HomeState::default(), Some(&doc), None, 0, 80, 24, false).join("\n");
        assert!(shown.contains("pickoption"), "got {shown:?}");
        assert!(!shown.contains('\u{1b}'));
        assert!(!shown.contains('\u{7}'));
    }

    #[test]
    fn home_lines_carry_no_banned_word() {
        // The ban covers words the TUI prints, never verbatim server
        // text: the fixture's own `why` says "installed", which the
        // TUI repeats word for word instead of rewording, so this
        // builds a neutral snapshot and checks the TUI's own lines.
        use crate::model::{AgentRow, FleetHeader, NeedsYou, NeedsYouItem, Verdict};
        let doc = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(1_000_000.0),
                ..Default::default()
            }),
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-a1".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(1),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                started_at: Some(999_000.0),
                ..Default::default()
            }])),
            needs_you: Some(Section::Data(NeedsYou {
                verdict: Verdict {
                    sentence: Some("1 thing needs you (1 running, 0 waiting, 0 held).".to_string()),
                    ..Default::default()
                },
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#1".to_string()),
                    title: Some("Pick one".to_string()),
                    why: Some("Two options wait.".to_string()),
                    do_: Some("Answer now.".to_string()),
                    since: Some(999_000.0),
                    ..Default::default()
                }],
            })),
            ..Default::default()
        };
        let shown =
            home_lines(&HomeState::default(), Some(&doc), None, 0, 80, 24, false).join("\n");
        for banned in words::BANNED {
            assert!(
                !shown.contains(banned),
                "{shown:?} carries banned {banned:?}"
            );
        }
    }
}
