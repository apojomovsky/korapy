//! The Home slot: verdict, needs-you, running now, motions, focus, help.
//!
//! T2 owns the Home rows, the full motion set, pane focus, the `za`
//! fold, the `gn`/`ga` jumps (`gp` stays quiet until T3 draws Peek)
//! and the `?` help overlay. Every
//! builder here formats only what the snapshot sent: the verdict
//! sentence verbatim, the server-sent status word per row, ages as
//! `now` minus a sent timestamp. The hint bar and the help overlay
//! both come from the one key table, so they can never disagree.

use crate::app::Effect;
use crate::keys::{help_text, hint_text_spans, Action};
use crate::layout::{breakpoint, Breakpoint, Pane};
use crate::model::{AgentRow, NeedsYouItem, Section, Snapshot};
use crate::table::{Align, CellSeg, Cut, ToneSpan};
use crate::theme::Tone;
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
    /// The viewport width the Tab cycle probes, mirrored from the
    /// terminal size through `Event::Resize` beside the height: Tab
    /// skips a pane that draws no block at the current size, and the
    /// probe needs the real width to answer.
    pub view_width: usize,
    /// Whether the `?` help overlay is open.
    pub show_help: bool,
    /// The boxed help scroll offset in rows: `j`/`k` and the page
    /// keys scroll the key rows under the pinned legend tail while
    /// the overlay is open.
    pub help_scroll: usize,
    /// The `?` help line naming what the startup detection picked
    /// (`colour: 16 (COLORTERM unset), theme dark`), resolved once
    /// beside the palette and stored: the help overlay shows what
    /// was detected, and `:theme` switches never rewrite it.
    pub help_color: String,
    /// Whether the Limits overlay is open: at the 80-119 widths a
    /// first Tab on the Limits pane opens it over the below-the-fold
    /// rows, and Esc closes it.
    pub limits_overlay: bool,
    /// The Limits scroll cursor: the index of the row the window
    /// opens on. Tab sets it to the first hidden row, j/k moves it
    /// across the hidden rows while the overlay is open (clamped to
    /// the last live window start), and across every row in the
    /// stacked and narrow panes below 80 columns.
    pub limits_cursor: usize,
    /// The first below-the-fold Limits row when the overlay opened:
    /// the overlay window shows exactly the hidden remainder and
    /// its j/k range never scrolls past this row back into the rows
    /// the closed pair already shows. Read only while open.
    pub limits_open_first: usize,
}

impl Default for HomeState {
    fn default() -> Self {
        HomeState {
            fold_ended: true,
            focus: Pane::NeedsYou,
            need_cursor: 0,
            view_height: 20,
            view_width: 80,
            show_help: false,
            help_scroll: 0,
            help_color: String::new(),
            limits_overlay: false,
            limits_cursor: 0,
            limits_open_first: 0,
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

/// The sections the Home data-problem list checks, in web Home
/// order (`HOME_SECTIONS` in `home.js`): the `ERROR_SECTIONS` plus
/// the `github` panel, which the web checks for an `{"error"}`
/// body too, minus `pipeline`, whose error always rides with the
/// tickets error it mirrors, so one line names the outage. `projects`
/// has no web slot, so it prints last. The other panels
/// (`attention`, `plan`, `holds`, `limits`) never error and never
/// print.
const HOME_SECTIONS: [&str; 10] = [
    "agents",
    "tickets",
    "needs_you",
    "quota",
    "github",
    "capacity",
    "resources",
    "disk",
    "drive",
    "projects",
];

/// Whether the named section reads as an unreadable source: the
/// `ERROR_SECTIONS` error variant, or the `github` panel's bare
/// failure body. Missing sections read as no reading, never as a
/// failure: only a built `{"error"}` body prints a line.
fn section_is_unreadable(snapshot: &Snapshot, name: &str) -> bool {
    if name == "github" {
        return snapshot.github_is_error();
    }
    snapshot.section_is_error(name)
}

/// One data-problem line per unreadable source behind the verdict
/// and limits cards, never hidden, in `HOME_SECTIONS` order.
pub fn data_problems(snapshot: &Snapshot) -> Vec<String> {
    HOME_SECTIONS
        .iter()
        .filter(|name| section_is_unreadable(snapshot, name))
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
    } else {
        let (value, unit) = words::age_bucket(secs);
        words::age_phrase(value, unit)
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
    } else {
        let (value, unit) = words::age_bucket(secs);
        words::duration_phrase(value, unit)
    }
}

/// The ticket ref for one agent row, or `no ticket` with no reading.
pub fn ticket_ref(row: &AgentRow) -> String {
    match (row.repo.as_deref(), row.number) {
        (Some(repo), Some(number)) if !repo.is_empty() => format!("{repo}#{number}"),
        _ => words::NO_TICKET.to_string(),
    }
}

/// The dashboard URL for one agent row: the ticket route under the
/// polled server address, built from the row's repo and number.
/// `None` with no ticket: the screen flashes instead of yanking an
/// invented address. The TUI never builds forge URLs itself; the
/// dashboard address is the only URL it can show or yank.
pub fn agent_link_for(snapshot: Option<&Snapshot>, id: &str, addr: &str) -> Option<String> {
    let row = crate::peek::row_for_id(snapshot, id)?;
    let repo = crate::render::clean(row.repo.as_deref().unwrap_or(""));
    if repo.is_empty() {
        return None;
    }
    let number = row.number?;
    Some(words::dashboard_url(addr, &format!("#/t/{repo}/{number}")))
}

/// The head line for one needs-you item: glyph, kind title in title
/// words, ref, title and age, every part cleaned. An unknown kind
/// renders under its own cleaned text, never an invented word and
/// never a control byte.
fn need_head(item: &NeedsYouItem, now: Option<f64>, ascii: bool) -> String {
    let kind = item.kind.as_deref().unwrap_or("");
    let title = crate::render::clean(words::kind_title(kind));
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

/// The Needs-you pane rows over the snapshot's own items, each
/// with its tone: heads carry `you`, why/do detail the dimmer text
/// tier, failures `err`. Rows never carry a mark: the frame windows
/// rows and tones together (so windowing can never part a row from
/// its colour) and the draw path reverses the cursor row instead.
/// Returns the rows with the cursor row's display index, shown only
/// while the pane holds focus.
/// One narrow Needs-you row over two lines: the ref, kind and age
/// on the first line, the title on the second. The title line
/// always reads, even when the title repeats the ref, so every
/// row holds the stride the narrow window steps. The ref leads
/// the first line, matching the ticket and the section 5 tier
/// text (ref, kind and age).
fn need_lines_narrow(item: &NeedsYouItem, now: Option<f64>, ascii: bool) -> Vec<String> {
    let kind = item.kind.as_deref().unwrap_or("");
    let title = crate::render::clean(words::kind_title(kind));
    let diamond = match crate::glyphs::glyph("needs-you") {
        Some(g) if ascii => g.ascii,
        Some(g) => g.unicode,
        None => '!',
    };
    let reference = crate::render::clean(item.ref_.as_deref().unwrap_or(""));
    let age = format_age(item.since, now);
    // A missing age reads the empty-age dot, like the ledger age
    // cell, never the `not reported` sentence inside a row.
    let first = if age == words::NOT_REPORTED {
        let dot = if ascii {
            crate::table::to_ascii(words::EMPTY_AGE)
        } else {
            words::EMPTY_AGE.to_string()
        };
        format!("  {diamond} {reference} {title} {dot}")
    } else {
        format!("  {diamond} {reference} {title} ({age})")
    };
    let name = crate::render::clean(item.title.as_deref().unwrap_or(""));
    // The second line falls back to the ref when the title names
    // nothing, so the pair never parts.
    let second = if name.is_empty() { reference } else { name };
    vec![first, format!("    {second}")]
}

fn needs_body(
    state: &HomeState,
    snapshot: &Snapshot,
    now: Option<f64>,
    ascii: bool,
    compact: bool,
    narrow: bool,
) -> (Vec<(String, Tone)>, Option<usize>) {
    let items = needs_items(snapshot);
    let mut rows = vec![(
        format!("{} ({})", words::NEEDS_YOU_TITLE, items.len()),
        Tone::Text,
    )];
    if snapshot.needs_you.is_none() || snapshot.section_is_error("needs_you") {
        // Ticket 1547: an errored section states its problem once.
        // The header data-problem line already names the section, so
        // the box carries only the short word plus the server's
        // detail (like the limits cards), never a third generic
        // sentence. A missing section (no error body) keeps the
        // list fallback.
        if snapshot.section_is_error("needs_you") {
            let detail = match &snapshot.needs_you {
                Some(crate::model::Section::Error { error }) => error.as_deref(),
                _ => None,
            };
            rows.push((
                words::data_problem_card_line("needs_you", detail),
                Tone::Err,
            ));
        } else {
            rows.push((words::LIST_FAILED.to_string(), Tone::Err));
        }
        return (rows, None);
    }
    if items.is_empty() {
        let rest = match &snapshot.needs_you {
            Some(Section::Data(needs)) => needs
                .verdict
                .sentence
                .as_deref()
                .map(|sentence| {
                    crate::render::clean(words::verdict_rest(sentence))
                        .trim()
                        .to_string()
                })
                .unwrap_or_default(),
            _ => String::new(),
        };
        let mut line = words::NOTHING_NEEDS_YOU.to_string();
        if !rest.is_empty() {
            line.push(' ');
            line.push_str(&rest);
        }
        rows.push((line, Tone::You));
        return (rows, None);
    }
    let mut cursor = None;
    for (index, item) in items.iter().enumerate() {
        if state.focus == Pane::NeedsYou && index == state.need_cursor {
            cursor = Some(rows.len());
        }
        if narrow {
            for line in need_lines_narrow(item, now, ascii) {
                rows.push((line, Tone::You));
            }
        } else {
            // The two-space lead the unmarked heads always carried, so
            // rows never shift between selected and unselected.
            rows.push((format!("  {}", need_head(item, now, ascii)), Tone::You));
        }
        // Compact detail belongs to the cursor item of the focused
        // pane: an unfocused pane compacts to heads only, so a
        // second item's why line never crowds a small screen.
        if compact && (index != state.need_cursor || state.focus != Pane::NeedsYou) {
            continue;
        }
        let why = crate::render::clean(item.why.as_deref().unwrap_or(""));
        if !why.is_empty() {
            rows.push((format!("    {}{why}", words::WHY_LABEL), Tone::Dim));
        }
        let task = crate::render::clean(item.do_.as_deref().unwrap_or(""));
        if !task.is_empty() {
            rows.push((format!("    {}{task}", words::DO_LABEL), Tone::Dim));
        }
    }
    (rows, cursor)
}

/// The Needs-you pane lines over the snapshot's own items. The
/// buffer renderer T5 draws calls this; `home_lines` below is the
/// same content with the rest of the Home screen around it. Rows
/// never carry a mark; the cursor index selects the reverse bar.
/// When `compact` holds, only the cursor item keeps its why/do
/// lines; the frame sets it when the full detail would overflow the
/// visible rows.
pub fn home_needs_block(
    state: &HomeState,
    snapshot: &Snapshot,
    now: Option<f64>,
    ascii: bool,
    compact: bool,
) -> Vec<String> {
    needs_body(state, snapshot, now, ascii, compact, false)
        .0
        .into_iter()
        .map(|(line, _)| line)
        .collect()
}

/// One Running-now row: glyph plus status word, ticket ref, role and
/// run time, every part cleaned. A worker and a reviewer on one
/// ticket are two rows because each carries its own role.
fn agent_line(row: &AgentRow, now: Option<f64>, ascii: bool) -> String {
    let cell = crate::glyphs::cell(row_status(row), ascii);
    let reference = crate::render::clean(&ticket_ref(row));
    let role = crate::render::clean(row.role.as_deref().unwrap_or(words::ROLE_NOT_RECORDED));
    let run = format_duration(row.started_at, now);
    format!("  {cell} {reference} {role} {run}")
}

/// One Running-now row over two lines for narrow terminals.
fn agent_lines_narrow(row: &AgentRow, now: Option<f64>, ascii: bool) -> Vec<String> {
    let cell = crate::glyphs::cell(row_status(row), ascii);
    let reference = crate::render::clean(&ticket_ref(row));
    let role = crate::render::clean(row.role.as_deref().unwrap_or(words::ROLE_NOT_RECORDED));
    let run = format_duration(row.started_at, now);
    // The two-space lead the unmarked rows always carried: the
    // reverse bar marks the cursor now, never a `>` prefix, so rows
    // never shift between selected and unselected.
    vec![format!("  {cell} {reference}"), format!("    {role} {run}")]
}

/// The Running-now pane rows in snapshot order, each with its
/// tone: the status word's hue (running accent, quiet warn, lost
/// and failed err, ended idle), the folded line idle. Rows never
/// carry a mark: the frame windows rows and tones together (so
/// windowing can never part a row from its colour) and the draw path
/// reverses the selected row instead. Returns the rows with the
/// selected row's display index, kept while either list-adjacent pane
/// holds focus: Esc returns focus to Running now but the open peek
/// still follows the same row.
fn agents_body(
    state: &HomeState,
    snapshot: &Snapshot,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    narrow: bool,
) -> (Vec<(String, Tone)>, Option<usize>) {
    if snapshot.agents.is_none() || snapshot.section_is_error("agents") {
        // Ticket 1547: like Needs you above, an errored agents section
        // names its section once in the header data-problem line and
        // carries only the short word plus detail here.
        if snapshot.section_is_error("agents") {
            let detail = match &snapshot.agents {
                Some(crate::model::Section::Error { error }) => error.as_deref(),
                _ => None,
            };
            return (
                vec![
                    (words::AGENTS_TITLE.to_string(), Tone::Text),
                    (words::data_problem_card_line("agents", detail), Tone::Err),
                ],
                None,
            );
        }
        return (
            vec![
                (words::AGENTS_TITLE.to_string(), Tone::Text),
                (words::AGENTS_FAILED.to_string(), Tone::Err),
            ],
            None,
        );
    }
    let rows = agent_rows(snapshot, state.fold_ended);
    let mut out = vec![(
        format!("{} ({})", words::AGENTS_TITLE, rows.len()),
        Tone::Text,
    )];
    let mut cursor = None;
    for row in &rows {
        if matches!(state.focus, Pane::Agents | Pane::Peek)
            && selected.is_some_and(|id| Some(id) == row.id.as_deref())
        {
            cursor = Some(out.len());
        }
        let tone = crate::theme::tone_for_status(row_status(row));
        if narrow {
            out.extend(
                agent_lines_narrow(row, now, ascii)
                    .into_iter()
                    .map(|line| (line, tone)),
            );
        } else {
            out.push((agent_line(row, now, ascii), tone));
        }
    }
    let hidden = ended_count(snapshot);
    if state.fold_ended && hidden > 0 {
        out.push((words::ended_line(hidden), Tone::Idle));
    }
    (out, cursor)
}

/// The Running-now pane lines in snapshot order. The buffer
/// renderer T5 draws calls this; `home_lines` below is the same
/// content with the rest of the Home screen around it. Rows never
/// carry a mark; the cursor index selects the reverse bar.
pub fn home_agents_block(
    state: &HomeState,
    snapshot: &Snapshot,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    narrow: bool,
) -> Vec<String> {
    agents_body(state, snapshot, selected, now, ascii, narrow)
        .0
        .into_iter()
        .map(|(line, _)| line)
        .collect()
}

/// The verdict line: the server's sentence verbatim (cleaned, so a
/// control byte in server text can never move the cursor), or the
/// no-reading wording with no sentence to repeat.
pub fn verdict_line(snapshot: Option<&Snapshot>) -> String {
    match snapshot.and_then(|doc| doc.needs_you.as_ref()) {
        Some(Section::Data(needs)) => needs
            .verdict
            .sentence
            .as_deref()
            .map(crate::render::clean)
            .unwrap_or_else(|| words::VERDICT_UNAVAILABLE.to_string()),
        _ => words::VERDICT_UNAVAILABLE.to_string(),
    }
}

/// The title line: the host plus the as-of freshness the ticker
/// keeps, or the no-snapshot wording before the first read. Down or
/// slow, the host stays beside the outage sentence with the
/// last-good age, so the header tells the outage instead of an
/// ever-growing age. Before the first read the cold address rides
/// along instead: the header names the tried address and the live
/// retry countdown.
pub fn title_line(
    snapshot: Option<&Snapshot>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
) -> String {
    match snapshot {
        Some(_) => crate::render::title_for(snapshot, age_s, outage),
        None if outage.is_outage() => crate::render::title_for(snapshot, age_s, outage),
        None => words::NO_SNAPSHOT_YET.to_string(),
    }
}

/// Where `Enter` on a needs-you item goes: the first agent row on
/// the item's ticket, the one-screen detail view for items with no
/// agent row, or the Limits pane for limit items (which name no
/// ticket of their own but read their sentence there). A doctor
/// finding opens the detail view too: the full why and do never
/// truncate there.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NeedTarget {
    /// Jump to this agent row first.
    Agent(String),
    /// Limit items, which open the Limits pane.
    Limits,
    /// Items with no agent row, which open the detail view.
    Detail,
    /// No target: stay quiet.
    None,
}

/// Resolve the `Enter` target for the cursor item. The jump lands
/// on a visible row only: a ticket whose rows all fold away (or that
/// names no row at all) opens the detail view instead of selecting
/// an invisible row no `>` mark can show. When a worker and a
/// reviewer share one ticket the first visible row in snapshot order
/// wins; selection keys on the id from there.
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
    if matches!(item.kind.as_deref(), Some("limit-blocked")) {
        return NeedTarget::Limits;
    }
    if let Some(reference) = item.ref_.as_deref() {
        if let Some((repo, number)) = words::ticket_parts(reference) {
            for row in agent_rows(doc, fold_ended) {
                if row.repo.as_deref() == Some(repo) && row.number == Some(number) {
                    if let Some(id) = row.id.clone() {
                        if !id.is_empty() {
                            return NeedTarget::Agent(id);
                        }
                    }
                }
            }
        }
    }
    NeedTarget::Detail
}

/// The needs-you item an `Enter` opened the detail view for: the
/// kind, ref and snapshot link that identify it across polls, so a
/// refetch that reorders the list never shows the wrong ticket
/// behind the view. The link rides along because kind+ref alone
/// collides for items that name no ticket, and `y` must copy the
/// cursor row's own route then, never the first row's.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct NeedDetail {
    /// The item kind (`decision`, `stuck`, `doctor`, ...).
    pub kind: String,
    /// The item ref (`repo-a#38`), empty when the item names none.
    pub ref_: String,
    /// The snapshot link (`#/t/repo-a/38`), empty when it sends none.
    pub link: String,
}

/// The detail identity for the cursor item, when the list names one.
pub fn need_detail_for(snapshot: Option<&Snapshot>, cursor: usize) -> Option<NeedDetail> {
    let doc = snapshot?;
    let items = needs_items(doc);
    let item = items.get(cursor)?;
    Some(NeedDetail {
        kind: item.kind.clone().unwrap_or_default(),
        ref_: item.ref_.clone().unwrap_or_default(),
        link: item.link.clone().unwrap_or_default(),
    })
}

/// The URL one detail identity names for the yank: the ticket URL
/// the server sent when it parses as one (cleaned sent text, shown
/// on the matching detail line), else the snapshot's route under
/// the polled server address. `None` when the item left the
/// snapshot or names neither: the yank flashes that instead of
/// copying an invented URL. The TUI never builds forge URLs
/// itself: without a server-sent ticket URL, the dashboard address
/// is the only URL it can show or yank.
pub fn need_link_for(
    snapshot: Option<&Snapshot>,
    detail: &NeedDetail,
    addr: &str,
) -> Option<String> {
    let doc = snapshot?;
    let items = needs_items(doc);
    let item = items.iter().find(|item| {
        item.kind.as_deref().unwrap_or_default() == detail.kind
            && item.ref_.as_deref().unwrap_or_default() == detail.ref_
            && item.link.as_deref().unwrap_or_default() == detail.link
    })?;
    let url = crate::render::clean(item.url.as_deref().unwrap_or(""));
    if let Some(ticket) = words::ticket_url(&url) {
        return Some(ticket.to_string());
    }
    let link = crate::render::clean(item.link.as_deref().unwrap_or(""));
    if link.is_empty() {
        None
    } else {
        Some(words::dashboard_url(addr, &link))
    }
}

/// The one-screen detail lines for a needs-you item: the kind and
/// ref, the full title, the ticket URL the server sent (only an
/// `http(s)` one, never a built forge URL), the dashboard URL for
/// the route the snapshot sent (under the polled server address),
/// the why and do lines in full, the label that put a decision
/// here, its age, and the one command that answers it. The Ticket
/// and Answer lines read only when the ref parses as `repo#number`:
/// a doctor finding names a tool, not a ticket, so its own `do`
/// text carries the command instead. Every part is cleaned sent
/// text, and nothing truncates: the draw path wraps these lines
/// instead. An item that left the snapshot reads as the pane's miss
/// line, never a stale ticket.
pub fn need_detail_lines(
    snapshot: Option<&Snapshot>,
    detail: &NeedDetail,
    now: Option<f64>,
    addr: &str,
) -> Vec<String> {
    let clean = crate::render::clean;
    let Some(doc) = snapshot else {
        return vec![words::NEED_GONE.to_string()];
    };
    let items = needs_items(doc);
    let Some(item) = items.iter().find(|item| {
        item.kind.as_deref().unwrap_or_default() == detail.kind
            && item.ref_.as_deref().unwrap_or_default() == detail.ref_
            && item.link.as_deref().unwrap_or_default() == detail.link
    }) else {
        return vec![words::NEED_GONE.to_string()];
    };
    let kind = clean(words::kind_title(item.kind.as_deref().unwrap_or("")));
    let reference = clean(item.ref_.as_deref().unwrap_or(""));
    let mut lines = vec![if reference.is_empty() {
        format!("{kind} {}", words::NO_TICKET)
    } else {
        format!("{kind} {reference}")
    }];
    let title = clean(item.title.as_deref().unwrap_or(""));
    if !title.is_empty() {
        lines.push(format!("{}{title}", words::DETAIL_TITLE_LABEL));
    }
    let ticket = words::ticket_parts(&reference);
    if ticket.is_some() {
        lines.push(format!("{}{reference}", words::DETAIL_TICKET_LABEL));
    }
    let url = clean(item.url.as_deref().unwrap_or(""));
    if let Some(ticket) = words::ticket_url(&url) {
        lines.push(format!("{}{ticket}", words::DETAIL_TICKET_URL_LABEL));
    }
    let link = clean(item.link.as_deref().unwrap_or(""));
    lines.push(format!(
        "{}{}",
        words::DETAIL_DASHBOARD_LABEL,
        if link.is_empty() {
            words::NOT_REPORTED.to_string()
        } else {
            words::dashboard_url(addr, &link)
        }
    ));
    let why = clean(item.why.as_deref().unwrap_or(""));
    if !why.is_empty() {
        lines.push(format!("{}{why}", words::WHY_LABEL));
    }
    let task = clean(item.do_.as_deref().unwrap_or(""));
    if !task.is_empty() {
        lines.push(format!("{}{task}", words::DO_LABEL));
    }
    if item.kind.as_deref() == Some("decision") {
        lines.push(format!(
            "{}{}",
            words::DETAIL_LABEL_LABEL,
            words::NEEDS_DECISION_LABEL
        ));
    }
    lines.push(format!(
        "{}{}",
        words::DETAIL_AGE_LABEL,
        format_age(item.since, now)
    ));
    if let Some(argv) = crate::answer_run::answer_argv(&reference, None, None, false) {
        lines.push(format!(
            "{}{}",
            words::DETAIL_ANSWER_LABEL,
            crate::answer_run::display_command(&argv)
        ));
    }
    lines
}

fn focus_next(pane: Pane, peek_open: bool) -> Pane {
    // Tab walks the drawn panes: Needs you, Running now, Limits,
    // and the peek pane while it is open. Panes that draw no block
    // at the current size are skipped by `advance_focus`, so focus
    // always lands on a visible rule.
    match (pane, peek_open) {
        (Pane::NeedsYou, _) => Pane::Agents,
        (Pane::Agents, _) => Pane::Limits,
        (Pane::Limits, true) => Pane::Peek,
        (Pane::Limits, false) => Pane::NeedsYou,
        (Pane::Peek, _) => Pane::NeedsYou,
    }
}

fn focus_prev(pane: Pane, peek_open: bool) -> Pane {
    // Mirrors `focus_next`: the drawn panes only, the peek pane
    // while it is open.
    match (pane, peek_open) {
        (Pane::NeedsYou, true) => Pane::Peek,
        (Pane::NeedsYou, false) => Pane::Limits,
        (Pane::Agents, _) => Pane::NeedsYou,
        (Pane::Limits, _) => Pane::Agents,
        (Pane::Peek, _) => Pane::Limits,
    }
}

/// Whether the terminal width lays Running now and Limits side by
/// side: the overlay tier, where the overlay re-windows the Limits
/// side from the first hidden row. Below it the tables stack, at
/// and above the wide width Peek joins below the pair.
fn overlay_width(width: usize) -> bool {
    width >= 80 && !crate::ledger::wide_columns(width)
}

/// The below-the-fold Limits rows at the mirrored size with the
/// first hidden index: the probe lays out the closed pair and
/// counts the drawn Limits rows, so the Tab gate and the opening
/// window read the same screen Tab would leave. Row counts never
/// depend on the glyph set or the footer age (both change text,
/// never lines), so the probe fixes those and varies only the
/// focus. No snapshot, off the overlay tier, an open help box, or
/// no hidden row all read zero, and Tab moves focus instead.
fn limits_hidden_below(
    state: &HomeState,
    selected: Option<&str>,
    snapshot: Option<&Snapshot>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> (usize, usize) {
    let Some(doc) = snapshot else {
        return (0, 0);
    };
    if !overlay_width(state.view_width) || state.show_help {
        return (0, 0);
    }
    let total = crate::limits::table_rows(doc, false, false).len();
    if total == 0 {
        return (0, 0);
    }
    let mut probe = state.clone();
    probe.limits_overlay = false;
    probe.focus = Pane::Limits;
    let width = state.view_width.min(u16::MAX as usize) as u16;
    let height = state.view_height.min(u16::MAX as usize) as u16;
    let frame = home_frame(
        &probe,
        snapshot,
        selected,
        0,
        crate::render::Outage::Live { read_s: None },
        width,
        height,
        false,
        peek,
        "",
        coloured,
    );
    let shown = frame
        .body
        .iter()
        .flat_map(|line| line.halves.iter())
        .filter(|half| half.table == TableTag::Limits && half.role == LineRole::Row)
        .count();
    (total.saturating_sub(shown), shown.min(total))
}

/// Whether Tab may park focus on the pane: the pane draws a block at
/// the current size. The probe runs the real frame with the candidate
/// focus and the pane's current peek lines (an open peek takes its
/// rows), so the answer can never drift from what the screen shows.
/// Row counts never depend on the glyph set or the footer age (both
/// change text, never lines), so the probe fixes those and varies
/// only the focus. Needs you and Running now always draw at least a
/// title (their fallback rows with no snapshot). Limits takes focus
/// only when it can show its title, the focus rule and at least one
/// row; the peek pane takes focus when open and drawn (its title and
/// rule always ride with it): a title-only pane names its focus in
/// bold with no rule, against the exactly-one-rule screen.
fn pane_draws(
    pane: Pane,
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> bool {
    let mut probe = state.clone();
    probe.focus = pane;
    let height = state.view_height.min(u16::MAX as usize) as u16;
    let frame = home_frame(
        &probe,
        snapshot,
        selected,
        0,
        crate::render::Outage::Live { read_s: None },
        state.view_width.min(u16::MAX as usize) as u16,
        height,
        false,
        peek,
        "",
        coloured,
    );
    // Limits takes focus only where it can show its title, its
    // rule and a row: a collapsed Limits (chrome only with its
    // scroll counts, or nothing at all) keeps no Tab or Enter focus.
    // A starved table never shrinks to its title alone: below its
    // chrome it hides and clears its title instead. The probe
    // focuses the pane, so the rule rides along wherever the title
    // and a row draw.
    let limits_rows = frame
        .body
        .iter()
        .flat_map(|line| line.halves.iter())
        .filter(|half| half.table == TableTag::Limits && half.role == LineRole::Row)
        .count();
    match pane {
        Pane::NeedsYou => !frame.needs_title.is_empty(),
        Pane::Agents => !frame.agents_title.is_empty(),
        Pane::Limits => !frame.limits_title.is_empty() && limits_rows > 0,
        Pane::Peek => !frame.peek_title.is_empty(),
    }
}

/// Whether `Enter` may park focus on the Limits pane: the one Tab
/// predicate, so both keys agree on where Limits can show its title,
/// its rule and a row.
pub fn limits_takes_focus(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> bool {
    pane_draws(Pane::Limits, state, snapshot, selected, peek, coloured)
}

/// Move focus to the nearest drawn pane when a resize strands it
/// where no block draws (120 to 80 with Peek focused leaves no heavy
/// underline until `Esc`). Tab already skips undrawn panes; a resize
/// keeps the current focus when it still draws, else steps forward
/// along the same cycle to the next drawn pane. When nothing draws
/// (the help overlay hides every block) focus stays put.
pub fn ensure_focus_visible(
    state: &mut HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) {
    // The overlay lives only on the side-by-side tier: a resize
    // off it closes the overlay before the focus probe runs.
    if state.limits_overlay && !overlay_width(state.view_width) {
        state.limits_overlay = false;
    }
    if pane_draws(state.focus, state, snapshot, selected, peek, coloured) {
        return;
    }
    let open = !peek.is_empty();
    let mut candidate = focus_next(state.focus, open);
    for _ in 0..4 {
        if pane_draws(candidate, state, snapshot, selected, peek, coloured) {
            state.focus = candidate;
            return;
        }
        candidate = focus_next(candidate, open);
    }
}

/// Step focus along the Tab cycle, skipping a pane that draws no
/// block at the current size. At most a full cycle is tried; when no
/// pane draws (the help overlay hides every block) the immediate
/// next keeps today's behaviour and Tab still moves.
fn advance_focus(
    state: &HomeState,
    selected: Option<&str>,
    snapshot: Option<&Snapshot>,
    peek: &[Vec<CellSeg>],
    step: fn(Pane, bool) -> Pane,
    coloured: bool,
) -> Pane {
    let open = !peek.is_empty();
    let first = step(state.focus, open);
    let mut candidate = first;
    for _ in 0..3 {
        if pane_draws(candidate, state, snapshot, selected, peek, coloured) {
            return candidate;
        }
        candidate = step(candidate, open);
    }
    if pane_draws(candidate, state, snapshot, selected, peek, coloured) {
        candidate
    } else {
        first
    }
}

/// The last window start the open Limits overlay may show: the
/// open window holds its cap of rows from the cursor, so past
/// `len - cap` the view stops moving while the cursor still does
/// (dead keys). The cap rides the real layout, so the probe
/// renders the overlay at the mirrored size with the cursor on
/// the opening row and counts the drawn Limits rows: that count
/// is the cap while rows still hide, and when every remaining row
/// fits the window never moves past its opening row.
fn overlay_cursor_max(
    state: &HomeState,
    selected: Option<&str>,
    snapshot: Option<&Snapshot>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> usize {
    let Some(doc) = snapshot else {
        return 0;
    };
    let len = crate::limits::table_rows(doc, false, false).len();
    if len == 0 {
        return 0;
    }
    let first = state.limits_open_first.min(len - 1);
    let mut probe = state.clone();
    probe.focus = Pane::Limits;
    probe.limits_overlay = true;
    probe.limits_cursor = first;
    probe.limits_open_first = first;
    let width = state.view_width.min(u16::MAX as usize) as u16;
    let height = state.view_height.min(u16::MAX as usize) as u16;
    let frame = home_frame(
        &probe,
        snapshot,
        selected,
        0,
        crate::render::Outage::Live { read_s: None },
        width,
        height,
        false,
        peek,
        "",
        coloured,
    );
    let shown = frame
        .body
        .iter()
        .flat_map(|line| line.halves.iter())
        .filter(|half| half.table == TableTag::Limits && half.role == LineRole::Row)
        .count();
    if shown == 0 {
        return first;
    }
    if shown >= len.saturating_sub(first) {
        first
    } else {
        len.saturating_sub(shown).max(first)
    }
}

/// Move the focused list by `delta` rows, clamped to its ends. The
/// agent selection keys on ids, never row indexes; the needs-you
/// cursor keys on the sent item order. Limits scrolls wherever it
/// draws: the open overlay windows from the cursor across the
/// hidden rows (clamped to the last live window start, never
/// scrolling past it), and the stacked and narrow panes window
/// from the same cursor with no lower clamp. Peek scrolling
/// belongs to its own slot, so motions stay quiet there.
fn step(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    delta: isize,
    peek: &[Vec<CellSeg>],
    coloured: bool,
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
        Pane::Limits if state.limits_overlay => {
            let len = crate::limits::table_rows(doc, false, false).len();
            let first = state.limits_open_first.min(len.saturating_sub(1));
            if len == 0 {
                state.limits_cursor = 0;
                return;
            }
            let max =
                overlay_cursor_max(state, selected.as_deref(), snapshot, peek, coloured).max(first);
            state.limits_cursor =
                (state.limits_cursor as isize + delta).clamp(first as isize, max as isize) as usize;
        }
        Pane::Limits => {
            let len = crate::limits::table_rows(doc, false, false).len();
            if len == 0 {
                state.limits_cursor = 0;
                return;
            }
            state.limits_cursor =
                (state.limits_cursor as isize + delta).clamp(0, len as isize - 1) as usize;
        }
        Pane::Peek => {}
    }
}

/// Jump the focused list to its first or last row.
fn edge(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    last: bool,
    peek: &[Vec<CellSeg>],
    coloured: bool,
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
        Pane::Limits if state.limits_overlay => {
            let len = crate::limits::table_rows(doc, false, false).len();
            let first = state.limits_open_first.min(len.saturating_sub(1));
            state.limits_cursor = if len == 0 || !last {
                first
            } else {
                overlay_cursor_max(state, selected.as_deref(), snapshot, peek, coloured).max(first)
            };
        }
        Pane::Limits => {
            let len = crate::limits::table_rows(doc, false, false).len();
            state.limits_cursor = if len == 0 || !last { 0 } else { len - 1 };
        }
        Pane::Peek => {}
    }
}

/// Whether the peek pane would draw with peek focus: the pane is
/// open and the frame draws it at the mirrored size, so `p` and
/// `gp` never park focus where no pane shows.
pub fn peek_focus_draws(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> bool {
    if peek.is_empty() {
        return false;
    }
    let mut probe = state.clone();
    probe.focus = Pane::Peek;
    pane_draws(Pane::Peek, &probe, snapshot, selected, peek, coloured)
}

/// Handle one Home-group action. Counts arrive as signed steps from
/// the app layer (`5j` is down five, `5k` up five); every other
/// action spends the pending count by resolving alone. The focus
/// order depends on `peek`: Tab walks the peek pane only while it is
/// drawn, and the probe reads the same lines the frame lays out, so
/// a skipped pane can never be a drawn one.
pub fn on_action(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    action: Action,
    peek: &[Vec<CellSeg>],
    coloured: bool,
) -> Vec<Effect> {
    match action {
        Action::MoveUp => step(state, selected, snapshot, -1, peek, coloured),
        Action::MoveDown => step(state, selected, snapshot, 1, peek, coloured),
        Action::MoveCount(n) => step(state, selected, snapshot, n as isize, peek, coloured),
        Action::FirstRow => edge(state, selected, snapshot, false, peek, coloured),
        Action::LastRow => edge(state, selected, snapshot, true, peek, coloured),
        Action::HalfDown => {
            let half = (state.view_height / 2).max(1) as isize;
            step(state, selected, snapshot, half, peek, coloured);
        }
        Action::HalfUp => {
            let half = (state.view_height / 2).max(1) as isize;
            step(state, selected, snapshot, -half, peek, coloured);
        }
        Action::FoldEnded => {
            state.fold_ended = !state.fold_ended;
            ensure_selection(state, selected, snapshot);
        }
        Action::FocusNext => {
            // The Limits overlay toggles from Tab and `l`: a first
            // press on the Limits pane at the 80-119 widths opens the
            // overlay in place instead of moving on, and the next
            // press moves on with it closed. The overlay opens only
            // while the pair actually hides Limits rows below the
            // fold: the window opens on the first hidden row, j/k
            // scrolls it, and Esc closes it.
            if state.focus == Pane::Limits
                && !state.limits_overlay
                && overlay_width(state.view_width)
            {
                let (below, first) =
                    limits_hidden_below(state, selected.as_deref(), snapshot, peek, coloured);
                if below > 0 {
                    state.limits_overlay = true;
                    state.limits_cursor = first;
                    state.limits_open_first = first;
                } else {
                    state.focus = advance_focus(
                        state,
                        selected.as_deref(),
                        snapshot,
                        peek,
                        focus_next,
                        coloured,
                    );
                }
            } else {
                state.focus = advance_focus(
                    state,
                    selected.as_deref(),
                    snapshot,
                    peek,
                    focus_next,
                    coloured,
                );
                if state.focus != Pane::Limits {
                    state.limits_overlay = false;
                }
            }
        }
        Action::FocusPrev => {
            state.focus = advance_focus(
                state,
                selected.as_deref(),
                snapshot,
                peek,
                focus_prev,
                coloured,
            );
            if state.focus != Pane::Limits {
                state.limits_overlay = false;
            }
        }
        Action::Close => {
            // Esc dismisses the Limits overlay in place, staying on
            // the Limits pane; with no overlay open it stays quiet
            // here (the app layer owns help, the agent view and peek
            // focus).
            if state.limits_overlay {
                state.limits_overlay = false;
            }
        }
        Action::JumpNeeds => {
            state.focus = Pane::NeedsYou;
            state.limits_overlay = false;
        }
        Action::JumpAgents => {
            state.focus = Pane::Agents;
            state.limits_overlay = false;
        }
        // The `gp` jump moves focus to the peek pane while it
        // draws and stays quiet otherwise, so focus never parks
        // where no pane shows (below 120 columns the pane draws no
        // poll and takes no focus).
        Action::JumpPeek => {
            if peek_focus_draws(state, snapshot, selected.as_deref(), peek, coloured) {
                state.focus = Pane::Peek;
            }
        }
        Action::Help => {
            state.show_help = !state.show_help;
            if state.show_help {
                state.help_scroll = 0;
            }
        }
        _ => {}
    }
    Vec::new()
}

/// How one Home body line draws: titles bold when hot, the one heavy
/// rule accent, the selected row reversed, everything else its tone.
/// `draw_home` maps these; `flatten` keeps the text, so the plain
/// print shares the frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LineRole {
    /// A table title (inside its top border).
    Title,
    /// The underline below a header: heavy (accent) when hot.
    Rule,
    /// The column-name header row.
    Header,
    /// A body row.
    Row,
    /// The fixed detail line at a focused foot.
    Detail,
    /// A top or bottom border.
    Border,
}

/// Which table one body line belongs to: the block readers filter on
/// this, so the pair sides stay addressable after the join.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum TableTag {
    Needs,
    Agents,
    Limits,
    Peek,
}

/// One half of a Home body line: a full-width line carries one half,
/// a pair-joined line carries the left and right halves (the shared
/// junction column belongs to the join, so the right half drops its
/// left edge when drawn).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BodyHalf {
    /// The rendered text (with its own edges).
    pub text: String,
    /// The base tone; titles and rules resolve theirs from `hot`.
    pub tone: Tone,
    /// The per-cell tone spans measured in display columns by the
    /// table helper (never the painter): empty reads the whole half
    /// in the base tone, the pre-per-cell model.
    pub spans: Vec<crate::table::ToneSpan>,
    /// How the draw path styles this half.
    pub role: LineRole,
    /// Whether the half belongs to the focused table.
    pub hot: bool,
    /// Whether the reverse selection bar covers this half.
    pub selected: bool,
    /// Whether the half reads dim in its tone (ended rows).
    pub dim: bool,
    /// Which table this half belongs to.
    pub table: TableTag,
}

/// One Home body line: one half, or two for a pair-joined line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BodyLine {
    /// The halves left to right.
    pub halves: Vec<BodyHalf>,
    /// The left table's outer width (pair-joined lines only).
    pub left_width: usize,
}

impl BodyLine {
    /// A full-width line.
    pub fn full(half: BodyHalf) -> Self {
        BodyLine {
            halves: vec![half],
            left_width: 0,
        }
    }

    /// A pair-joined line sharing one border column.
    pub fn pair(left: BodyHalf, right: BodyHalf, left_width: usize) -> Self {
        BodyLine {
            halves: vec![left, right],
            left_width,
        }
    }

    /// The flattened text: the single half, or the two halves joined
    /// on their shared junction column.
    pub fn text(&self) -> String {
        match self.halves.as_slice() {
            [half] => half.text.clone(),
            [left, right] => crate::table::pair_row(&left.text, &right.text),
            _ => String::new(),
        }
    }
}

/// One table's laid-out content: the windowed body halves with their
/// tones, the fixed detail half and the bottom-border labels. The
/// assembler adds the top border, header and underline around these.
pub struct SideTable {
    /// The table title (with its count), empty while hidden.
    pub title: String,
    /// The fitted column widths.
    pub widths: Vec<usize>,
    /// The header row of column names (empty for the peek pane).
    pub header: BodyHalf,
    /// Whether the underline below the header is heavy (focused).
    pub heavy: bool,
    /// The windowed body halves.
    pub rows: Vec<BodyHalf>,
    /// The display index of the selected row, for the reverse bar.
    pub selected: Option<usize>,
    /// The fixed detail half at the foot, when the side holds focus.
    pub detail: Option<BodyHalf>,
    /// The bottom-border labels (fold, scroll counts).
    pub bottom_labels: Vec<String>,
}

/// The window of rows keeping the cursor row visible: from the top
/// while the cursor fits, then sliding so the cursor stays visible.
/// Returns the visible rows with the row counts hidden above and
/// below, so the bottom border can name them and no row is dropped
/// silently. `row_lines` is the display lines per row (two on narrow
/// terminals): the cap snaps to whole rows and the window never
/// splits a row.
fn window<T: Clone>(
    rows: &[T],
    cursor: Option<usize>,
    cap: usize,
    row_lines: usize,
) -> (Vec<T>, usize, usize) {
    let row_lines = row_lines.max(1);
    let cap = (cap / row_lines).max(1) * row_lines;
    if rows.len() <= cap {
        return (rows.to_vec(), 0, 0);
    }
    let first = match cursor {
        Some(at) => {
            let mut first = (at + row_lines).saturating_sub(cap);
            first -= first % row_lines;
            while first + cap <= at {
                first += row_lines;
            }
            first
        }
        None => 0,
    };
    let shown = rows.iter().skip(first).take(cap).cloned().collect();
    let above = first / row_lines;
    let below = (rows.len() - first - cap.min(rows.len() - first)) / row_lines;
    (shown, above, below)
}

/// Window rows into a content cap that may be zero: an empty cap
/// shows no rows, while the scroll counts still name every hidden
/// row on the side it hides (the cursor row counts below, so above
/// plus drawn plus below still equals the total). A starved table
/// draws its chrome only instead of forcing a row past its take and
/// overflowing the screen.
fn window_capped<T: Clone>(
    rows: &[T],
    cursor: Option<usize>,
    cap: usize,
    row_lines: usize,
) -> (Vec<T>, usize, usize) {
    // A cursor past the last row parks on it: every caller clamps
    // already, and the window holds even for a stale one.
    let cursor = cursor.map(|at| at.min(rows.len().saturating_sub(1)));
    if cap == 0 {
        let total = rows.len();
        let at = cursor.unwrap_or(0).min(total);
        let unit = row_lines.max(1);
        return (Vec::new(), at / unit, (total - at) / unit);
    }
    window(rows, cursor, cap, row_lines)
}

/// The bottom-border scroll label: both hidden counts when rows
/// hide on both sides, else the one side that hides. Empty when the
/// window shows every row, so a fitting table keeps a plain border.
/// Above plus drawn plus below always equals the table total. Limits
/// and Peek keep these directional counts; T2's lists use
/// [`hidden_marker`] instead, so both lists share one baseline.
fn scroll_label(above: usize, below: usize) -> String {
    if above > 0 && below > 0 {
        words::more_above_below(above, below)
    } else if below > 0 {
        words::more_below(below)
    } else if above > 0 {
        words::more_above(above)
    } else {
        String::new()
    }
}
/// The one-line hidden-rows marker for a T2 list footer: `+N more`
/// for N hidden rows, empty when the list shows every row, so a
/// fitting list keeps a plain border or title. Needs-you counts the
/// windowed-out rows; Running-now adds the folded-ended rows the
/// fold label names with their unfold key, so the folded line reads
/// as hidden too. Both lists share this baseline in the ledger
/// borders and the narrow titles.
fn hidden_marker(hidden: usize) -> String {
    if hidden > 0 {
        words::more_hidden(hidden)
    } else {
        String::new()
    }
}
/// The title row: the host plus the as-of freshness in text-2,
/// with the loop chip right-aligned when it fits: `●` ok, a paused
/// loop `‖` warn, and the chip words in text. Down, the host stays
/// beside the down sentence; before the first read the tried address
/// rides along. Every part is cleaned sent text or words.
fn title_row(
    snapshot: Option<&Snapshot>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: usize,
    ascii: bool,
) -> HeaderLine {
    let left = title_line(snapshot, age_s, outage);
    // Out, the title names the outage only: the loop chip stays
    // with the live as-of title, so a stale chip never reads as
    // current beside the outage sentence.
    if outage.is_outage() {
        return HeaderLine::plain(left, Tone::Err);
    }
    let Some(doc) = snapshot else {
        return HeaderLine::plain(left, Tone::Dim);
    };
    let Some(chip) = loop_chip(doc) else {
        return HeaderLine::plain(left, Tone::Dim);
    };
    // The loop glyph beside the loop words: running reads its dot in
    // ok, paused its held bars in warn (the chip line below carries
    // the limits chips with their own glyphs).
    let (key, tone) = if chip == words::LOOP_PAUSED {
        ("held", Tone::Warn)
    } else {
        ("running", Tone::Ok)
    };
    let mark = match crate::glyphs::glyph(key) {
        Some(glyph) if ascii => glyph.ascii,
        Some(glyph) => glyph.unicode,
        None => return HeaderLine::plain(left, Tone::Dim),
    };
    let chip_text = format!("{mark} {chip}");
    let gap = width.saturating_sub(
        crate::table::display_width(&left) + crate::table::display_width(&chip_text),
    );
    let mut line = left;
    if gap >= 2 {
        line.extend(std::iter::repeat_n(' ', gap));
    } else {
        line.push_str("  ");
    }
    let mut spans = Vec::new();
    spans.extend(ToneSpan::of(
        0,
        crate::table::display_width(&line),
        Tone::Dim,
    ));
    let start = crate::table::display_width(&line);
    line.push_str(&chip_text);
    let mark_end = start + crate::table::display_width(&mark.to_string());
    spans.extend(ToneSpan::of(start, mark_end, tone));
    spans.extend(ToneSpan::of(
        mark_end + 1,
        crate::table::display_width(&line),
        Tone::Text,
    ));
    HeaderLine {
        text: line,
        tone: Tone::Dim,
        bold: false,
        spans,
    }
}

/// The verdict line: the needs-you diamond beside the server's
/// sentence verbatim, or the no-reading wording with no sentence.
/// The whole line reads you bold.
fn verdict_row(snapshot: Option<&Snapshot>, ascii: bool) -> HeaderLine {
    let sentence = verdict_line(snapshot);
    if snapshot.is_none() {
        return HeaderLine::plain(sentence, Tone::Text);
    }
    let mark = match crate::glyphs::glyph("needs-you") {
        Some(glyph) if ascii => glyph.ascii,
        Some(glyph) => glyph.unicode,
        None => return HeaderLine::plain(sentence, Tone::Text),
    };
    HeaderLine {
        text: format!("{mark} {sentence}"),
        tone: Tone::You,
        bold: true,
        spans: Vec::new(),
    }
}

/// The tone glyph key per limits chip tone: `ok` reads its check,
/// `warn` its triangle, `held` its bars. Any other tone stays off
/// the screen, like the unknown chip text.
fn chip_mark(tone: &str) -> Option<&'static str> {
    match tone {
        "ok" => Some("ok"),
        "warn" => Some("warning"),
        "held" => Some("held"),
        _ => None,
    }
}

/// The chip line: every `limits.verdict[]` chip the server sent, each
/// beside its tone glyph, in document order. The loop chip rides the
/// title row, so the screen names each chip once. The server repeats
/// the loop pause inside the verdict, so when the derived pause chip
/// shows those two server texts stay off the line and the pause still
/// reads once. Chips carry no counts the server did not send. The
/// glyph reads its tone (ok, warn, or idle for held) with the word
/// in text.
fn chips_row(snapshot: &Snapshot, ascii: bool) -> Option<HeaderLine> {
    let limits = snapshot.limits.as_ref()?;
    let paused = loop_chip(snapshot).as_deref() == Some(words::LOOP_PAUSED);
    let mut line = String::new();
    let mut spans = Vec::new();
    for chip in &limits.verdict {
        let Some(key) = chip_mark(chip.tone.as_deref().unwrap_or("")) else {
            continue;
        };
        let text = crate::render::clean(chip.text.as_deref().unwrap_or(""));
        if text.trim().is_empty() {
            continue;
        }
        // The duplication only exists when the pause shows: a
        // running countdown never coincides with a server loop
        // chip, so a verbatim pause text then stays on the line
        // like any other server-sent chip.
        if paused && (text == words::LOOP_PAUSED || text == words::LOOP_FROZEN) {
            continue;
        }
        let mark = match crate::glyphs::glyph(key) {
            Some(glyph) if ascii => glyph.ascii,
            Some(glyph) => glyph.unicode,
            None => continue,
        };
        if !line.is_empty() {
            line.push_str("   ");
        }
        let tone = match key {
            "ok" => Tone::Ok,
            "warning" => Tone::Warn,
            _ => Tone::Idle,
        };
        let start = crate::table::display_width(&line);
        line.push(mark);
        spans.extend(ToneSpan::of(
            start,
            crate::table::display_width(&line),
            tone,
        ));
        line.push(' ');
        let start = crate::table::display_width(&line);
        line.push_str(&text);
        spans.extend(ToneSpan::of(
            start,
            crate::table::display_width(&line),
            Tone::Text,
        ));
    }
    if line.is_empty() {
        return None;
    }
    Some(HeaderLine {
        text: line,
        tone: Tone::Text,
        bold: false,
        spans,
    })
}

/// The header rows: the title row, the verdict, the chip line, the
/// pipeline strip and the data-problem lines. Before the first read
/// the cold title reads in the error tone with the tunnel hint below
/// it and the list-fallback lines stay out.
fn header_rows(
    snapshot: Option<&Snapshot>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: usize,
    ascii: bool,
) -> Vec<HeaderLine> {
    let mut header = vec![title_row(snapshot, age_s, outage, width, ascii)];
    let Some(doc) = snapshot else {
        if outage.cold().is_some() {
            header.push(HeaderLine::plain(
                words::TUNNEL_HINT.to_string(),
                Tone::Text,
            ));
        } else {
            header.push(HeaderLine::plain(
                words::VERDICT_UNAVAILABLE.to_string(),
                Tone::Text,
            ));
        }
        return header;
    };
    header.push(verdict_row(Some(doc), ascii));
    if let Some(chips) = chips_row(doc, ascii) {
        header.push(chips);
    }
    let (strip, strip_spans) = crate::ledger::pipeline_strip(doc, width, ascii);
    header.push(HeaderLine {
        text: strip,
        tone: Tone::Text,
        bold: false,
        spans: strip_spans,
    });
    for problem in data_problems(doc) {
        header.push(HeaderLine::plain(problem, Tone::Err));
    }
    header
}

/// One unwindowed Needs-you body row: the fitted cells with their
/// per-cell tones. A sentence row carries one line across the whole
/// table instead of column cells (the empty-list calm line, the
/// failure line), the way Running now already spans its own sentence
/// rows.
struct NeedRow {
    cells: Vec<String>,
    cuts: Vec<Cut>,
    tones: Vec<Tone>,
    span: bool,
}

/// The unwindowed Needs-you content: body rows with their per-cell
/// tones, the cursor index, the fixed detail text with its spans and
/// the cursor ref (with whether the fitted cell cuts it, so the
/// detail line can carry the full ref). An empty list reads its calm
/// line; an unreadable section its failure line. No row carries a
/// mark: the draw path reverses the cursor row instead.
fn needs_content(
    snapshot: Option<&Snapshot>,
    state: &HomeState,
    now: Option<f64>,
    ascii: bool,
    wide: bool,
    coloured: bool,
) -> (
    Vec<NeedRow>,
    usize,
    Option<Vec<crate::table::CellSeg>>,
    String,
) {
    // A sentence row spans the whole table: the failure sentence
    // for a missing or unreadable section, never squeezed into one
    // column cell. An errored section carries only the short word
    // plus the server's detail (ticket 1547: the header data-problem
    // line already names the section once); a missing section keeps
    // the list fallback.
    let failed = || NeedRow {
        cells: vec![words::LIST_FAILED.to_string()],
        cuts: vec![Cut::Right],
        tones: vec![Tone::Err],
        span: true,
    };
    let card = |detail: Option<&str>| NeedRow {
        cells: vec![words::data_problem_card_line("needs_you", detail)],
        cuts: vec![Cut::Right],
        tones: vec![Tone::Err],
        span: true,
    };
    let Some(doc) = snapshot else {
        return (vec![failed()], 0, None, String::new());
    };
    if doc.section_is_error("needs_you") {
        let detail = match &doc.needs_you {
            Some(crate::model::Section::Error { error }) => error.as_deref(),
            _ => None,
        };
        return (vec![card(detail)], 0, None, String::new());
    }
    if doc.needs_you.is_none() {
        return (vec![failed()], 0, None, String::new());
    }
    let items = needs_items(doc);
    if items.is_empty() {
        let rest = needs_verdict_rest(doc);
        let mut line = words::NOTHING_NEEDS_YOU.to_string();
        if !rest.is_empty() {
            line.push(' ');
            line.push_str(&rest);
        }
        return (
            vec![NeedRow {
                cells: vec![line],
                cuts: vec![Cut::Right],
                tones: vec![Tone::You],
                span: true,
            }],
            0,
            None,
            String::new(),
        );
    }
    let cursor = state.need_cursor.min(items.len().saturating_sub(1));
    let mut rows = Vec::with_capacity(items.len());
    for item in &items {
        rows.push(NeedRow {
            cells: crate::ledger::needs_row_cells(item, now, ascii, wide),
            cuts: crate::ledger::needs_row_cuts(item, wide),
            tones: crate::ledger::needs_row_tones(item, wide),
            span: false,
        });
    }
    // The NEXT STEP column only draws at 120 columns; the detail
    // line carries the `do` below that, so no `do` is ever lost.
    let detail = crate::ledger::needs_detail(items[cursor], ascii, coloured);
    let (full_ref, _) = crate::ledger::needs_ref_cell(items[cursor]);
    (rows, cursor, detail, full_ref)
}

/// The verdict rest past its `Nothing needs you.` lead, for the
/// empty-list row.
fn needs_verdict_rest(doc: &Snapshot) -> String {
    match &doc.needs_you {
        Some(Section::Data(needs)) => needs
            .verdict
            .sentence
            .as_deref()
            .map(|sentence| {
                crate::render::clean(words::verdict_rest(sentence))
                    .trim()
                    .to_string()
            })
            .unwrap_or_default(),
        _ => String::new(),
    }
}

/// One fitted body row ready to draw: the text with the tone spans
/// the table helper measured in display columns, the base tone for
/// the gaps, and whether the row reads dim (ended rows).
#[derive(Debug, Clone, PartialEq, Eq)]
struct FittedRow {
    /// The rendered text (with its own edges).
    text: String,
    /// The base tone the gaps read.
    tone: Tone,
    /// The per-cell tone spans.
    spans: Vec<ToneSpan>,
    /// Whether the row reads dim in its tones.
    dim: bool,
}

/// One unwindowed Running-now body row: the fitted cells with
/// their per-cell tones. Ended rows stay rows here; the fold happens
/// at windowing, where the fold count moves to the bottom border. A
/// spanned row carries one line across the whole table instead of
/// column cells (the empty-fleet head and entries, the failure
/// sentence).
struct RunRow {
    cells: Vec<String>,
    cuts: Vec<Cut>,
    tones: Vec<Tone>,
    /// Span one line across the table instead of fitting columns.
    span: bool,
    /// Ended rows read dim in their tone.
    dim: bool,
}

/// The unwindowed Running-now content: body rows with their status
/// tones and the selected index. An empty fleet lists the next starts
/// the plan section names under a `Next starts` head, so an empty
/// fleet still tells the operator what comes next. An unreadable
/// section reads its failure line.
fn running_content(
    snapshot: Option<&Snapshot>,
    state_fold_ended: bool,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    wide: bool,
) -> (Vec<RunRow>, Option<usize>) {
    // A sentence row spans the whole table: the failure sentence
    // for an unreadable section, never squeezed into one cell. An
    // errored section carries only the short word plus the server's
    // detail (ticket 1547); a missing section keeps the fallback.
    let failed = || RunRow {
        cells: vec![words::AGENTS_FAILED.to_string()],
        cuts: vec![Cut::Right],
        tones: vec![Tone::Err],
        span: true,
        dim: false,
    };
    let card = |detail: Option<&str>| RunRow {
        cells: vec![words::data_problem_card_line("agents", detail)],
        cuts: vec![Cut::Right],
        tones: vec![Tone::Err],
        span: true,
        dim: false,
    };
    let Some(doc) = snapshot else {
        return (vec![failed()], None);
    };
    if doc.section_is_error("agents") {
        let detail = match &doc.agents {
            Some(crate::model::Section::Error { error }) => error.as_deref(),
            _ => None,
        };
        return (vec![card(detail)], None);
    }
    if doc.agents.is_none() {
        return (vec![failed()], None);
    }
    let rows = agent_rows(doc, state_fold_ended);
    if rows.is_empty() {
        // An empty fleet still names what comes next: the `Next
        // starts` head with one spanned line per planned start, so
        // no sentence squeezes into a column cell.
        let mut out = vec![RunRow {
            cells: vec![words::NEXT_STARTS.to_string()],
            cuts: vec![Cut::Right],
            tones: vec![Tone::Text],
            span: true,
            dim: false,
        }];
        for entry in next_starts_entries(doc) {
            out.push(RunRow {
                cells: vec![entry],
                cuts: vec![Cut::Right],
                tones: vec![Tone::Idle],
                span: true,
                dim: true,
            });
        }
        return (out, None);
    }
    let mut out = Vec::with_capacity(rows.len());
    let mut selected_idx = None;
    for row in &rows {
        if selected.is_some_and(|id| Some(id) == row.id.as_deref()) && selected_idx.is_none() {
            selected_idx = Some(out.len());
        }
        let ended = row_status(row) == "ended";
        out.push(RunRow {
            cells: crate::ledger::running_row_cells(row, now, ascii, wide),
            cuts: crate::ledger::running_row_cuts(row, wide),
            tones: crate::ledger::running_row_tones(row, wide),
            span: false,
            dim: ended,
        });
    }
    (out, selected_idx)
}

/// The empty-fleet next-start entries from `plan.next`: the ticket
/// (or the planned `what`) with what it waits on, every part cleaned
/// sent text. Nothing when the plan names no entries.
fn next_starts_entries(doc: &Snapshot) -> Vec<String> {
    let Some(plan) = doc.plan.as_ref() else {
        return Vec::new();
    };
    let entries = match &plan.next {
        Some(crate::model::ListOrUnknown::Items(entries)) => entries,
        _ => return Vec::new(),
    };
    entries
        .iter()
        .filter_map(|entry| {
            let what = crate::render::clean(
                entry
                    .ticket
                    .as_deref()
                    .or(entry.what.as_deref())
                    .unwrap_or(""),
            );
            let waits = crate::render::clean(entry.waits.as_deref().unwrap_or(""));
            if what.is_empty() && waits.is_empty() {
                return None;
            }
            if waits.is_empty() {
                Some(what)
            } else if what.is_empty() {
                Some(waits)
            } else {
                Some(format!("{what}: {waits}"))
            }
        })
        .collect()
}
/// Distribute body rows over tables in priority order: each table
/// keeps its floor first (with its chrome), then the remaining rows
/// go to wants in order. Chrome is 4 per ledger table (top, header,
/// rule, bottom) and 3 for the peek pane (top, rule, bottom).
/// Detail lines ride inside the content caps. Takes are all or
/// nothing: a table that cannot afford its chrome hides (its title
/// stays empty, so the focus probe skips it) instead of drawing a
/// clipped table.
/// Returns the content caps with each table's take, so assembly
/// draws exactly its take: full chrome with up to `cap` rows, and
/// nothing at all for a hidden table.
fn share(body: usize, wants: &[(usize, usize, usize)]) -> (Vec<usize>, Vec<usize>) {
    // Every table keeps its floor first (with its chrome), then the
    // remaining rows go to wants in order. A windowed table names the
    // rows it could not show in its scroll label, so none is dropped
    // silently while it draws. A table below its chrome hides
    // instead: its title clears, Tab skips it, and its rows wait for
    // a taller screen.
    let mut caps = vec![0; wants.len()];
    let mut takes = vec![0; wants.len()];
    let mut rem = body;
    for (i, &(_, floor, chrome)) in wants.iter().enumerate() {
        let take = if rem < chrome {
            0
        } else {
            (floor + chrome).min(rem)
        };
        takes[i] = take;
        caps[i] = take.saturating_sub(chrome);
        rem -= take;
    }
    for (i, &(want, _, _)) in wants.iter().enumerate() {
        if rem == 0 {
            break;
        }
        // A hidden table stays hidden: reviving it with fewer rows
        // than its chrome would clip the table it cannot afford.
        if takes[i] == 0 {
            continue;
        }
        let give = want.saturating_sub(caps[i]).min(rem);
        caps[i] += give;
        takes[i] += give;
        rem -= give;
    }
    (caps, takes)
}

/// Fit one Limits row into its table: meter cells through the
/// spec with their per-cell tones (the fill in the row's
/// server-sent tone, the track in the unfocused border, the tick in
/// text, the percentage bold in the tone, the note in text-2),
/// sentence rows spanning `READING` (and `NOTE` at 120 columns).
fn fit_limit_row(
    row: &crate::limits::LimitRow,
    spec: &crate::ledger::Spec,
    wide: bool,
    outer: usize,
    ascii: bool,
) -> FittedRow {
    use crate::limits::LimitSpan;
    match row.span {
        LimitSpan::Cells => {
            let mut cells = vec![vec![crate::table::CellSeg::plain(
                row.name.clone(),
                row.tone,
            )]];
            cells.push(row.reading.clone());
            let mut cuts = vec![Cut::Right, Cut::Right];
            let mut widths = spec.widths.clone();
            let mut aligns = spec.aligns.clone();
            if wide {
                cells.push(vec![crate::table::CellSeg::plain(
                    row.note.clone(),
                    row.note_tone,
                )]);
                cuts.push(Cut::Right);
            } else {
                widths.truncate(2);
                aligns.truncate(2);
            }
            let (text, spans) =
                crate::table::body_row_spans(&cells, &widths, &aligns, &cuts, ascii);
            FittedRow {
                text,
                tone: Tone::Text,
                spans,
                dim: false,
            }
        }
        LimitSpan::ReadingNote => {
            let merged_width = spec.widths[1] + 3 + spec.widths[2];
            let mut merged = row.reading.clone();
            merged.push(crate::table::CellSeg::plain("   ".to_string(), Tone::Text));
            merged.push(crate::table::CellSeg::plain(
                row.note.clone(),
                row.note_tone,
            ));
            let cells = vec![
                vec![crate::table::CellSeg::plain(row.name.clone(), row.tone)],
                merged,
            ];
            let widths = vec![spec.widths[0], merged_width];
            let aligns = vec![Align::Left, Align::Left];
            let cuts = vec![Cut::Right, Cut::Right];
            let (text, spans) =
                crate::table::body_row_spans(&cells, &widths, &aligns, &cuts, ascii);
            FittedRow {
                text,
                tone: Tone::Text,
                spans,
                dim: false,
            }
        }
        LimitSpan::All => {
            let (text, spans) = crate::table::body_row_spans(
                std::slice::from_ref(&row.reading),
                &[outer.saturating_sub(4)],
                &[Align::Left],
                &[Cut::Right],
                ascii,
            );
            FittedRow {
                text,
                tone: Tone::Text,
                spans,
                dim: false,
            }
        }
    }
}

/// Split a pair-joined border line into its halves: the left half
/// keeps the shared junction column, and the right half starts
/// with it, so the halves join back to the line through
/// [`crate::table::pair_row`] (which drops the right half's
/// first column onto the shared junction). Widths count display
/// columns, so a wide label never moves the junction.
fn split_pair(line: &str, left_outer: usize) -> (String, String) {
    use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};
    if UnicodeWidthStr::width(line) <= left_outer {
        return (line.to_string(), String::new());
    }
    let mut left = String::new();
    let mut taken = 0usize;
    let mut chars = line.chars().peekable();
    while let Some(&ch) = chars.peek() {
        let w = UnicodeWidthChar::width(ch).unwrap_or(0);
        if taken + w > left_outer {
            break;
        }
        left.push(ch);
        taken += w;
        chars.next();
    }
    let rest: String = chars.collect();
    // The junction column belongs to both halves: the left half
    // ends with it and the right half starts with it. The draw
    // path drops the right half's first column onto the junction
    // and the flatten path joins on it, so both read one line.
    let right = if taken == left_outer {
        match left.chars().next_back() {
            Some(junction) => {
                let mut joined = String::new();
                joined.push(junction);
                joined.push_str(&rest);
                joined
            }
            None => rest,
        }
    } else {
        rest
    };
    (left, right)
}

/// Assemble one full-width table: top border, header, underline, body
/// rows, the detail line and the bottom border. A table sharing its
/// bottom row with the table below omits its own bottom border: the
/// table below opens with its attached top border on that row
/// instead, so no `└┘` hangs under an `├┤`. The focused table draws
/// heavy in accent: the unfocused ones thin in the border tone, with
/// their titles in text. `selected` is the display index of the
/// reverse-bar row.
#[allow(clippy::too_many_arguments)]
fn assemble_table(
    title: &str,
    widths: &[usize],
    header: String,
    heavy: bool,
    hot: bool,
    tag: TableTag,
    rows: Vec<FittedRow>,
    selected: Option<usize>,
    detail: Option<FittedRow>,
    bottom_labels: &[String],
    omit_bottom: bool,
    ascii: bool,
) -> Vec<BodyLine> {
    use crate::table::{bottom_border, top_border, underline};
    let mut lines = Vec::new();
    let push = |lines: &mut Vec<BodyLine>,
                text: String,
                tone: Tone,
                spans: Vec<ToneSpan>,
                role: LineRole,
                selected: bool,
                dim: bool| {
        lines.push(BodyLine::full(BodyHalf {
            text,
            tone,
            spans,
            role,
            hot,
            selected,
            dim,
            table: tag,
        }));
    };
    // The frame chrome: the focused title in accent, unfocused
    // borders and titles in the border tone and text.
    let title_tone = if hot { Tone::Accent } else { Tone::Border };
    let (top, marks) = top_border(title, widths, heavy, ascii);
    let title_spans: Vec<ToneSpan> = marks
        .into_iter()
        .filter_map(|(start, end)| {
            ToneSpan::of(start, end, if hot { Tone::Accent } else { Tone::Text })
        })
        .collect();
    push(
        &mut lines,
        top,
        title_tone,
        title_spans,
        LineRole::Title,
        false,
        false,
    );
    if !header.is_empty() {
        push(
            &mut lines,
            header,
            Tone::Text,
            Vec::new(),
            LineRole::Header,
            false,
            false,
        );
    }
    push(
        &mut lines,
        underline(widths, heavy, ascii),
        if heavy { Tone::Accent } else { Tone::Border },
        Vec::new(),
        LineRole::Rule,
        false,
        false,
    );
    for (index, row) in rows.into_iter().enumerate() {
        let FittedRow {
            text,
            tone,
            spans,
            dim,
        } = row;
        push(
            &mut lines,
            text,
            tone,
            spans,
            LineRole::Row,
            selected == Some(index),
            dim,
        );
    }
    if let Some(detail) = detail {
        push(
            &mut lines,
            detail.text,
            detail.tone,
            detail.spans,
            LineRole::Detail,
            false,
            detail.dim,
        );
    }
    if !omit_bottom {
        let labels: Vec<&str> = bottom_labels.iter().map(String::as_str).collect();
        let (bottom, marks) = bottom_border(&labels, widths, heavy, ascii);
        let label_spans: Vec<ToneSpan> = marks
            .into_iter()
            .filter_map(|(start, end)| ToneSpan::of(start, end, Tone::Text))
            .collect();
        push(
            &mut lines,
            bottom,
            if hot { Tone::Accent } else { Tone::Border },
            label_spans,
            LineRole::Border,
            hot,
            false,
        );
    }
    lines
}

/// Assemble the pair: the shared top border, the joined header, the
/// per-side underline, the joined body rows, the detail line and the
/// shared bottom border. Shorter sides pad with blank halves, so
/// every joined line is exactly `left + right - 1` columns. A pair
/// sharing its bottom row with the peek pane below omits its own
/// bottom border: peek opens with its attached top border on that
/// row instead.
#[allow(clippy::too_many_arguments)]
fn assemble_pair(
    left_title: &str,
    left_widths: &[usize],
    left_header: &str,
    left_heavy: bool,
    left_hot: bool,
    left_rows: Vec<FittedRow>,
    left_selected: Option<usize>,
    left_detail: Option<FittedRow>,
    left_labels: &[String],
    right_title: &str,
    right_widths: &[usize],
    right_header: &str,
    right_heavy: bool,
    right_hot: bool,
    right_rows: Vec<FittedRow>,
    right_selected: Option<usize>,
    right_detail: Option<FittedRow>,
    right_labels: &[String],
    left_outer: usize,
    attached_top: bool,
    omit_bottom: bool,
    ascii: bool,
) -> Vec<BodyLine> {
    use crate::table::{pair_bottom, pair_top, pair_underline};
    let mut lines = Vec::new();
    let halves = |text: String,
                  tone: Tone,
                  spans: Vec<ToneSpan>,
                  role: LineRole,
                  hot: bool,
                  selected: bool,
                  dim: bool,
                  table: TableTag| {
        BodyHalf {
            text,
            tone,
            spans,
            role,
            hot,
            selected,
            dim,
            table,
        }
    };
    let no_spans = Vec::new;
    // The shared top border, split on the junction column. Detached
    // when no table draws above: the pair opens the screen with its
    // own corners instead of hanging a junction under nothing. Each
    // side draws its own heaviness.
    let (top, top_marks) = pair_top(
        left_title,
        left_widths,
        right_title,
        right_widths,
        attached_top,
        left_hot,
        right_hot,
        ascii,
    );
    let (top_left, top_right) = split_pair(&top, left_outer);
    let (top_marks_left, top_marks_right) = split_spans(&top_marks, left_outer);
    lines.push(BodyLine {
        halves: vec![
            halves(
                top_left,
                if left_hot { Tone::Accent } else { Tone::Border },
                title_spans(top_marks_left, left_hot),
                LineRole::Title,
                left_hot,
                false,
                false,
                TableTag::Agents,
            ),
            halves(
                top_right,
                if right_hot {
                    Tone::Accent
                } else {
                    Tone::Border
                },
                title_spans(top_marks_right, right_hot),
                LineRole::Title,
                right_hot,
                false,
                false,
                TableTag::Limits,
            ),
        ],
        left_width: left_outer,
    });
    // The joined header row: header rows read text bold.
    lines.push(BodyLine::pair(
        halves(
            left_header.to_string(),
            Tone::Text,
            no_spans(),
            LineRole::Header,
            left_hot,
            false,
            false,
            TableTag::Agents,
        ),
        halves(
            right_header.to_string(),
            Tone::Text,
            no_spans(),
            LineRole::Header,
            right_hot,
            false,
            false,
            TableTag::Limits,
        ),
        left_outer,
    ));
    // The per-side underline, split on the junction column.
    let rule = pair_underline(left_widths, right_widths, left_heavy, right_heavy, ascii);
    let (rule_left, rule_right) = split_pair(&rule, left_outer);
    lines.push(BodyLine {
        halves: vec![
            halves(
                rule_left,
                if left_heavy {
                    Tone::Accent
                } else {
                    Tone::Border
                },
                no_spans(),
                LineRole::Rule,
                left_hot,
                false,
                false,
                TableTag::Agents,
            ),
            halves(
                rule_right,
                if right_heavy {
                    Tone::Accent
                } else {
                    Tone::Border
                },
                no_spans(),
                LineRole::Rule,
                right_hot,
                false,
                false,
                TableTag::Limits,
            ),
        ],
        left_width: left_outer,
    });
    // The joined body rows, padded with blank halves.
    let blank_left = blank_row(left_widths, ascii);
    let blank_right = blank_row(right_widths, ascii);
    let blank_row = || FittedRow {
        text: String::new(),
        tone: Tone::Text,
        spans: Vec::new(),
        dim: false,
    };
    let height = left_rows.len().max(right_rows.len());
    for index in 0..height {
        let row = left_rows.get(index).cloned().unwrap_or_else(|| FittedRow {
            text: blank_left.clone(),
            ..blank_row()
        });
        let left = halves(
            row.text,
            row.tone,
            row.spans,
            LineRole::Row,
            left_hot,
            left_selected == Some(index),
            row.dim,
            TableTag::Agents,
        );
        let row = right_rows.get(index).cloned().unwrap_or_else(|| FittedRow {
            text: blank_right.clone(),
            ..blank_row()
        });
        let right = halves(
            row.text,
            row.tone,
            row.spans,
            LineRole::Row,
            right_hot,
            right_selected == Some(index),
            row.dim,
            TableTag::Limits,
        );
        lines.push(BodyLine::pair(left, right, left_outer));
    }
    // The detail line on the focused side, blank on the other.
    match (left_detail, right_detail) {
        (Some(detail), None) => lines.push(BodyLine::pair(
            halves(
                detail.text,
                detail.tone,
                detail.spans,
                LineRole::Detail,
                left_hot,
                false,
                detail.dim,
                TableTag::Agents,
            ),
            halves(
                blank_right.clone(),
                Tone::Text,
                no_spans(),
                LineRole::Row,
                right_hot,
                false,
                false,
                TableTag::Limits,
            ),
            left_outer,
        )),
        (None, Some(detail)) => lines.push(BodyLine::pair(
            halves(
                blank_left.clone(),
                Tone::Text,
                no_spans(),
                LineRole::Row,
                left_hot,
                false,
                false,
                TableTag::Agents,
            ),
            halves(
                detail.text,
                detail.tone,
                detail.spans,
                LineRole::Detail,
                right_hot,
                false,
                detail.dim,
                TableTag::Limits,
            ),
            left_outer,
        )),
        _ => {}
    }
    // The shared bottom border, split on the junction column. A
    // pair sharing its bottom row with peek omits it: peek opens
    // with its attached top border on that row instead. Each side
    // draws its own heaviness; labels read text.
    if !omit_bottom {
        let (bottom, bottom_marks) = pair_bottom(
            &left_labels.iter().map(String::as_str).collect::<Vec<_>>(),
            left_widths,
            &right_labels.iter().map(String::as_str).collect::<Vec<_>>(),
            right_widths,
            left_hot,
            right_hot,
            ascii,
        );
        let (bottom_left, bottom_right) = split_pair(&bottom, left_outer);
        let (bottom_marks_left, bottom_marks_right) = split_spans(&bottom_marks, left_outer);
        lines.push(BodyLine {
            halves: vec![
                halves(
                    bottom_left,
                    if left_hot { Tone::Accent } else { Tone::Border },
                    title_spans(bottom_marks_left, false),
                    LineRole::Border,
                    left_hot,
                    false,
                    false,
                    TableTag::Agents,
                ),
                halves(
                    bottom_right,
                    if right_hot {
                        Tone::Accent
                    } else {
                        Tone::Border
                    },
                    title_spans(bottom_marks_right, false),
                    LineRole::Border,
                    right_hot,
                    false,
                    false,
                    TableTag::Limits,
                ),
            ],
            left_width: left_outer,
        });
    }
    lines
}

/// Split tone marks with a pair-joined line into each half's text
/// coordinates: the left half keeps the shared junction column and
/// the right half starts with it (the draw path drops it before
/// painting and shifts the spans past it). Marks outside a half
/// clip away; titles never reach the junction, so the clip only
/// guards.
/// The split title marks: the left and right halves' own ranges.
type SplitMarks = (Vec<(usize, usize)>, Vec<(usize, usize)>);

fn split_spans(marks: &[(usize, usize)], left_outer: usize) -> SplitMarks {
    let mut left = Vec::new();
    let mut right = Vec::new();
    for &(start, end) in marks {
        if start < left_outer && end > 0 {
            let span = (start, end.min(left_outer));
            if span.0 < span.1 {
                left.push(span);
            }
        }
        if end > left_outer - 1 {
            let span = (start.saturating_sub(left_outer - 1), end - (left_outer - 1));
            if span.0 < span.1 {
                right.push(span);
            }
        }
    }
    (left, right)
}

/// One title span per mark in the half's tone.
fn title_spans(marks: Vec<(usize, usize)>, hot: bool) -> Vec<ToneSpan> {
    let tone = if hot { Tone::Accent } else { Tone::Text };
    marks
        .into_iter()
        .filter_map(|(start, end)| ToneSpan::of(start, end, tone))
        .collect()
}

/// The follow-word suffix in a finished peek title line: `following`
/// reads ok, `scrolled, N above` reads warn. Searches the rendered
/// line (ASCII needles, so byte indices land on char boundaries),
/// returning display columns with the tone.
fn follow_suffix_cols(line: &str) -> Option<(usize, usize, Tone)> {
    let following = format!(" ({})", crate::words::FOLLOWING);
    if let Some(at) = line.find(&following) {
        let start = crate::table::display_width(&line[..at + 2]);
        let end = start + crate::table::display_width(&line[at + 2..at + following.len()]);
        return ToneSpan::of(start, end, Tone::Ok).map(|span| (span.start, span.end, span.tone));
    }
    let scrolled = format!("({}", crate::words::SCROLLED);
    if let Some(at) = line.find(&scrolled) {
        let rest = &line[at..];
        let close = rest.find(')').map(|i| i + 1).unwrap_or(rest.len());
        let start = crate::table::display_width(&line[..at + 1]);
        let end = start + crate::table::display_width(&rest[1..close]);
        return ToneSpan::of(start, end, Tone::Warn).map(|span| (span.start, span.end, span.tone));
    }
    None
}

/// One blank body half: empty cells with both edges, for padding the
/// shorter pair side.
fn blank_row(widths: &[usize], ascii: bool) -> String {
    let cells: Vec<String> = widths.iter().map(|_| String::new()).collect();
    let refs: Vec<&str> = cells.iter().map(String::as_str).collect();
    let aligns = vec![Align::Left; widths.len()];
    let cuts = vec![Cut::Right; widths.len()];
    crate::table::body_row(&refs, widths, &aligns, &cuts, ascii)
}
/// One header line: the title, verdict, chips, pipeline strip or
/// data-problem text with the tone the draw path paints, whether it
/// reads bold, and the tone spans its words carry (the verdict mark,
/// chip glyphs, strip counts).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HeaderLine {
    /// The rendered text.
    pub text: String,
    /// The base tone.
    pub tone: Tone,
    /// Whether the line reads bold in its tone (the verdict).
    pub bold: bool,
    /// The per-word tone spans measured in display columns.
    pub spans: Vec<crate::table::ToneSpan>,
}

impl HeaderLine {
    /// One plain header line: the whole line in its tone.
    pub fn plain(text: String, tone: Tone) -> Self {
        HeaderLine {
            text,
            tone,
            bold: false,
            spans: Vec::new(),
        }
    }
}

/// One laid-out Home screen: the header rows (title, verdict, chips,
/// the pipeline strip, data problems), the ledger tables with their
/// focus rules, the hint bar, and the focus. Rows are already
/// windowed to the visible height: the cursor row is always inside
/// the window, and the header and hint rows stay fixed while the
/// cursor moves. `draw_home` renders this; `home_lines` flattens it
/// for the text screens, so both paths show the same rows.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HomeFrame {
    /// Title, verdict, chips, the pipeline strip, data-problem lines.
    pub header: Vec<HeaderLine>,
    /// Every table line in draw order.
    pub body: Vec<BodyLine>,
    /// The hint bar for the focused pane.
    pub hint: String,
    /// The hint bar's tone spans: keys accent bold, labels text-2.
    pub hint_spans: Vec<crate::table::ToneSpan>,
    /// Which pane holds focus.
    pub focus: Pane,
    /// The active `/` query, threading the draw-path highlight.
    pub highlight: String,
    /// The Needs-you title (empty while hidden).
    pub needs_title: String,
    /// The Running-now title (empty while hidden).
    pub agents_title: String,
    /// The Limits title (empty while hidden).
    pub limits_title: String,
    /// The peek pane title (empty while hidden).
    pub peek_title: String,
    /// The peek body rows this frame shows (title excluded), the
    /// number the scroll clamp shares with the frame window so `G`
    /// parks exactly on the end the draw path paints. Zero while the
    /// peek pane is undrawn.
    pub peek_visible: usize,
    /// Whether each table carries the heavy underline.
    pub needs_heavy: bool,
    /// Whether each table carries the heavy underline.
    pub agents_heavy: bool,
    /// Whether each table carries the heavy underline.
    pub limits_heavy: bool,
    /// Whether each table carries the heavy underline.
    pub peek_heavy: bool,
}

impl HomeFrame {
    /// The Needs-you table texts in draw order.
    pub fn needs_block(&self) -> Vec<String> {
        self.table_texts(TableTag::Needs)
    }

    /// The Running-now table texts in draw order (left halves of
    /// pair-joined lines).
    pub fn agents_block(&self) -> Vec<String> {
        self.table_halves(TableTag::Agents, true)
    }

    /// The Limits table texts in draw order (right halves of
    /// pair-joined lines).
    pub fn limits_block(&self) -> Vec<String> {
        self.table_halves(TableTag::Limits, false)
    }

    /// The peek pane texts in draw order.
    pub fn peek_block(&self) -> Vec<String> {
        self.table_texts(TableTag::Peek)
    }

    /// Every body line flattened to its screen text.
    fn table_texts(&self, table: TableTag) -> Vec<String> {
        self.body
            .iter()
            .filter(|line| line.halves.iter().any(|half| half.table == table))
            .map(|line| line.text())
            .collect()
    }

    /// One side of the pair-joined lines: the left halves (Running
    /// now) or the right halves (Limits), each with its own edges.
    fn table_halves(&self, table: TableTag, left: bool) -> Vec<String> {
        self.body
            .iter()
            .filter_map(|line| {
                if line.halves.len() == 2 {
                    let half = if left {
                        &line.halves[0]
                    } else {
                        &line.halves[1]
                    };
                    if half.table == table {
                        return Some(half.text.clone());
                    }
                    return None;
                }
                let half = &line.halves[0];
                if half.table == table {
                    Some(half.text.clone())
                } else {
                    None
                }
            })
            .collect()
    }

    /// The header texts in draw order.
    pub fn header_texts(&self) -> Vec<String> {
        self.header.iter().map(|line| line.text.clone()).collect()
    }

    /// The header as one joined block, for assertions.
    pub fn header_text(&self) -> String {
        self.header_texts().join("\n")
    }

    /// Flatten the frame to full-width screen lines: the header, the
    /// tables and the fixed bottom hint row. Empty blocks stay out,
    /// so the help overlay is the help text plus the hint bar only.
    pub fn flatten(&self) -> Vec<String> {
        let mut lines = self.header_texts();
        lines.extend(self.body.iter().map(|line| line.text()));
        lines.push(self.hint.clone());
        lines
    }

    /// The flattened frame without the hint bar: the `--plain`
    /// print shares the one frame assembly but names no keys.
    pub fn flatten_without_hint(&self) -> Vec<String> {
        let mut lines = self.header_texts();
        lines.extend(self.body.iter().map(|line| line.text()));
        lines
    }
}

/// The heavy rule marking the focused pane: a full-width run under
/// the title, never colour alone. The ledger tables draw this as
/// their heavy underline; the narrow panes (no borders) draw it bare.
/// ASCII mirrors it with `=`.
pub(crate) fn focus_rule(width: usize, ascii: bool) -> String {
    let mark = if ascii { '=' } else { '\u{2501}' };
    std::iter::repeat_n(mark, width).collect()
}

/// Lay out the Home screen at a size. Panes share the rows between
/// the fixed header and the fixed hint bar: the Needs-you table on
/// top, Running now and Limits sharing one border row below it (side
/// by side from 80 columns up, stacked below that), and the peek pane
/// below the pair at 120 columns and up. Content rows window into
/// their caps with the cursor kept visible; the fixed detail line
/// rides with the focused table's cap, and the bottom borders name
/// the fold and the scroll counts. Below 60 columns the panes keep
/// their narrow rows (the narrow-width ticket owns those tiers).
#[allow(clippy::too_many_arguments)]
/// Whether colour-gated marks may read (the `★` recommended
/// marker): true at every depth but `NO_COLOR`, derived from the
/// stored palette by the caller.
pub fn home_frame(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    ascii: bool,
    peek: &[Vec<CellSeg>],
    highlight: &str,
    coloured: bool,
) -> HomeFrame {
    // Unscrolled callers pin nothing: with the offset parked at zero
    // the tail pin can never move the window, so no head rides along.
    // The following word preserves the exact legacy windowing for
    // these probe and print paths.
    home_frame_with_scroll(
        state, snapshot, selected, age_s, outage, width, height, ascii, peek, None, 0, true,
        highlight, coloured,
    )
}

/// Lay out the Home screen with the peek pane's scroll offset: the
/// peek rows arrive unscrolled (the title plus the full body), so the
/// offset rides alongside while the frame windows the rows it shows.
/// `peek_head` is the newest entry's head row in those same rows:
/// when one body row is left, a following window pins the head
/// instead of a bare continuation line, while a paused window holds
/// the clamped offset (ticket 1969). Every caller without a scrolled
/// peek uses [`home_frame`], which parks the offset at zero.
#[allow(clippy::too_many_arguments)]
pub fn home_frame_with_scroll(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    ascii: bool,
    peek: &[Vec<CellSeg>],
    peek_head: Option<usize>,
    peek_scroll: usize,
    peek_following: bool,
    highlight: &str,
    coloured: bool,
) -> HomeFrame {
    let width_u16 = width;
    let width = width as usize;
    let wide = crate::ledger::wide_columns(width);
    // The Enter verb follows the selected row: what Enter does on
    // Needs you depends on the cursor item's target, and on Running
    // now on whether a row is selected at all. A quiet row passes
    // `None`, so the bar never advertises a silent key.
    let enter_word = match state.focus {
        Pane::NeedsYou => match need_enter_target(snapshot, state.need_cursor, state.fold_ended) {
            NeedTarget::Agent(_) => Some(words::OPEN_WORD),
            NeedTarget::Limits => Some(words::LIMITS_WORD),
            NeedTarget::Detail => Some(words::DETAILS_WORD),
            NeedTarget::None => None,
        },
        Pane::Agents => {
            if selected.is_some_and(|id| crate::peek::row_for_id(snapshot, id).is_some()) {
                Some(words::OPEN_WORD)
            } else {
                None
            }
        }
        Pane::Peek | Pane::Limits => None,
    };
    let (hint, hint_spans) = hint_text_spans(state.focus, width_u16, enter_word);
    let header = header_rows(snapshot, age_s, outage, width, ascii);
    let mut frame = HomeFrame {
        header,
        body: Vec::new(),
        hint,
        hint_spans,
        focus: state.focus,
        highlight: highlight.to_string(),
        needs_title: String::new(),
        agents_title: String::new(),
        limits_title: String::new(),
        peek_title: String::new(),
        needs_heavy: false,
        agents_heavy: false,
        limits_heavy: false,
        peek_heavy: false,
        peek_visible: 0,
    };
    if state.show_help {
        // The help overlay is the help text plus the detected colour
        // line, so `?` names what the startup picked.
        for line in help_text().lines() {
            frame
                .header
                .push(HeaderLine::plain(line.to_string(), Tone::Text));
        }
        if !state.help_color.is_empty() {
            frame
                .header
                .push(HeaderLine::plain(state.help_color.clone(), Tone::Dim));
        }
        return frame;
    }
    if snapshot.is_none() && outage.cold().is_some() {
        return frame;
    }
    if width < 60 {
        narrow_frame(&mut frame, state, snapshot, selected, ascii, width, height);
        return frame;
    }
    ledger_frame(
        &mut frame,
        state,
        snapshot,
        selected,
        ascii,
        width,
        height,
        peek,
        peek_head,
        peek_scroll,
        peek_following,
        wide,
        coloured,
    );
    frame
}
/// The ledger Home: the Needs-you table on top, Running now and
/// Limits sharing one border row below it (side by side from 80
/// columns up, stacked below that), and the peek pane below the pair
/// at 120 columns and up. Content rows window into their caps with
/// the cursor kept visible; the fixed detail line rides with the
/// focused table's cap, and the bottom borders name the fold and the
/// scroll counts.
#[allow(clippy::too_many_arguments)]
fn ledger_frame(
    frame: &mut HomeFrame,
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    ascii: bool,
    width: usize,
    height: u16,
    peek: &[Vec<CellSeg>],
    peek_head: Option<usize>,
    peek_scroll: usize,
    peek_following: bool,
    wide: bool,
    coloured: bool,
) {
    let now = snapshot
        .and_then(|doc| doc.fleet_header.as_ref())
        .and_then(|header| header.now);
    let side = width >= 80;
    let focused = state.focus;
    let body = (height as usize).saturating_sub(frame.header.len() + 1);

    // --- Needs content (unwindowed) ---
    let (need_rows, cursor, detail_text, ref_full) =
        needs_content(snapshot, state, now, ascii, wide, coloured);
    let spec_n = crate::ledger::needs_spec(width);
    let need_fitted: Vec<FittedRow> = need_rows
        .iter()
        .map(|row| {
            if row.span {
                let cell = vec![crate::table::CellSeg::plain(
                    row.cells.join(" "),
                    row.tones[0],
                )];
                let (text, spans) = crate::table::body_row_spans(
                    std::slice::from_ref(&cell),
                    &[width.saturating_sub(4)],
                    &[Align::Left],
                    &[Cut::Right],
                    ascii,
                );
                FittedRow {
                    text,
                    tone: row.tones[0],
                    spans,
                    dim: false,
                }
            } else {
                let cells: Vec<Vec<crate::table::CellSeg>> = row
                    .cells
                    .iter()
                    .zip(row.tones.iter())
                    .map(|(cell, tone)| vec![crate::table::CellSeg::plain(cell.clone(), *tone)])
                    .collect();
                let (text, spans) = crate::table::body_row_spans(
                    &cells,
                    &spec_n.widths,
                    &spec_n.aligns,
                    &row.cuts,
                    ascii,
                );
                FittedRow {
                    text,
                    tone: Tone::Text,
                    spans,
                    dim: false,
                }
            }
        })
        .collect();
    // The fitted cursor ref: when the table cuts it, the detail line
    // carries the full ref.
    let ref_cut = {
        let cut = if words::ticket_parts(&crate::render::clean(&ref_full)).is_some() {
            Cut::Left
        } else {
            Cut::Right
        };
        let cut_width = spec_n.widths.get(1).copied().unwrap_or(0);
        !ref_full.is_empty() && crate::table::truncate(&ref_full, cut_width, cut, ascii) != ref_full
    };
    // The fixed detail line: the ref prefix in text when the table
    // cut it, then the why/do labels in text-3 with their sentences
    // in text. The single cell fits exactly like a span row, so the
    // spans measure the fitted text.
    let detail_n: Option<FittedRow> = if focused == Pane::NeedsYou {
        match detail_text {
            Some(mut segments) => {
                if ref_cut {
                    let mut prefixed = vec![
                        crate::table::CellSeg::plain(ref_full.clone(), Tone::Text),
                        crate::table::CellSeg::plain("  ".to_string(), Tone::Text),
                    ];
                    prefixed.append(&mut segments);
                    segments = prefixed;
                }
                let (text, spans) = crate::table::body_row_spans(
                    &[segments],
                    &[width.saturating_sub(4)],
                    &[Align::Left],
                    &[Cut::Right],
                    ascii,
                );
                Some(FittedRow {
                    text,
                    tone: Tone::Text,
                    spans,
                    dim: false,
                })
            }
            // A left-truncated ref with no why, do or options still
            // names the full ref: without it the cut repo reads
            // nowhere on Home.
            None if ref_cut => {
                let (text, spans) = crate::table::body_row_spans(
                    &[vec![crate::table::CellSeg::plain(
                        ref_full.clone(),
                        Tone::Text,
                    )]],
                    &[width.saturating_sub(4)],
                    &[Align::Left],
                    &[Cut::Right],
                    ascii,
                );
                Some(FittedRow {
                    text,
                    tone: Tone::Text,
                    spans,
                    dim: false,
                })
            }
            None => None,
        }
    } else {
        None
    };
    let d_n = usize::from(detail_n.is_some());

    // --- Running content (unwindowed, folded) ---
    let pair_left = (width * 11) / 20;
    let run_outer = if side { pair_left } else { width };
    let spec_r = crate::ledger::running_spec(run_outer, wide);
    let (run_rows, run_selected) =
        running_content(snapshot, state.fold_ended, selected, now, ascii, wide);
    let run_fitted: Vec<FittedRow> = run_rows
        .iter()
        .map(|row| {
            if row.span {
                let cell = vec![crate::table::CellSeg::plain(
                    row.cells.join(" "),
                    row.tones[0],
                )];
                let (text, spans) = crate::table::body_row_spans(
                    std::slice::from_ref(&cell),
                    &[run_outer.saturating_sub(4)],
                    &[Align::Left],
                    &[Cut::Right],
                    ascii,
                );
                FittedRow {
                    text,
                    tone: row.tones[0],
                    spans,
                    dim: row.dim,
                }
            } else {
                let cells: Vec<Vec<crate::table::CellSeg>> = if row.dim {
                    // Ended rows read whole-row idle: every cell
                    // carries the idle tone under the dim flag.
                    row.cells
                        .iter()
                        .map(|cell| vec![crate::table::CellSeg::plain(cell.clone(), Tone::Idle)])
                        .collect()
                } else {
                    row.cells
                        .iter()
                        .zip(row.tones.iter())
                        .map(|(cell, tone)| vec![crate::table::CellSeg::plain(cell.clone(), *tone)])
                        .collect()
                };
                let (text, spans) = crate::table::body_row_spans(
                    &cells,
                    &spec_r.widths,
                    &spec_r.aligns,
                    &row.cuts,
                    ascii,
                );
                FittedRow {
                    text,
                    tone: if row.dim { Tone::Idle } else { Tone::Text },
                    spans,
                    dim: row.dim,
                }
            }
        })
        .collect();
    let hidden_ended = snapshot
        .map(|doc| {
            if state.fold_ended {
                ended_count(doc)
            } else {
                0
            }
        })
        .unwrap_or(0);
    let fold_label = if hidden_ended > 0 {
        words::ended_fold_label(hidden_ended, ascii)
    } else {
        String::new()
    };

    // --- Limits content (unwindowed) ---
    let lim_outer = if side { width - pair_left + 1 } else { width };
    let spec_l = crate::ledger::limits_spec(lim_outer, wide);
    let lim_unfitted: Vec<crate::limits::LimitRow> = snapshot
        .map(|doc| crate::limits::table_rows(doc, ascii, wide))
        .unwrap_or_default();
    let lim_fitted: Vec<FittedRow> = lim_unfitted
        .iter()
        .map(|row| fit_limit_row(row, &spec_l, wide, lim_outer, ascii))
        .collect();
    let detail_l: Option<FittedRow> = if focused == Pane::Limits {
        snapshot
            .map(crate::limits::detail_sentences)
            .filter(|sentences| !sentences.is_empty())
            .map(|sentences| {
                let (text, spans) = crate::table::body_row_spans(
                    &[vec![crate::table::CellSeg::plain(
                        sentences.join("  "),
                        Tone::Dim,
                    )]],
                    &[lim_outer.saturating_sub(4)],
                    &[Align::Left],
                    &[Cut::Right],
                    ascii,
                );
                FittedRow {
                    text,
                    tone: Tone::Dim,
                    spans,
                    dim: false,
                }
            })
    } else {
        None
    };
    let d_p = usize::from(detail_l.is_some());

    // --- Peek content ---
    let peek_drawn = !peek.is_empty() && crate::ledger::peek_draws(width);
    let (peek_title_text, peek_rows) = if peek_drawn {
        (crate::peek::row_text(&peek[0]), peek[1..].to_vec())
    } else {
        (String::new(), Vec::new())
    };

    // --- Titles and counts ---
    // An unreadable section states its data problem once (in the
    // header list and its spanned row); its title carries no count,
    // because there is nothing counted to name.
    let needs_errored = snapshot
        .map(|doc| doc.needs_you.is_none() || doc.section_is_error("needs_you"))
        .unwrap_or(true);
    let agents_errored = snapshot
        .map(|doc| doc.agents.is_none() || doc.section_is_error("agents"))
        .unwrap_or(true);
    let needs_count = snapshot.map(|doc| needs_items(doc).len()).unwrap_or(0);
    let agents_count = snapshot
        .map(|doc| agent_rows(doc, state.fold_ended).len())
        .unwrap_or(0);
    frame.needs_title = if needs_errored {
        words::NEEDS_YOU_TITLE.to_string()
    } else {
        format!("{} ({needs_count})", words::NEEDS_YOU_TITLE)
    };
    frame.agents_title = if agents_errored {
        words::AGENTS_TITLE.to_string()
    } else {
        format!("{} ({agents_count})", words::AGENTS_TITLE)
    };
    frame.limits_title = words::LIMITS_TITLE.to_string();
    frame.peek_title = peek_title_text;
    frame.needs_heavy = focused == Pane::NeedsYou;
    frame.agents_heavy = focused == Pane::Agents;
    frame.limits_heavy = focused == Pane::Limits;
    frame.peek_heavy = focused == Pane::Peek && peek_drawn;

    // --- Sizing cascade: the focused table first, then visual order ---
    let n_full = need_fitted.len();
    let r_full = run_fitted.len();
    let l_full = lim_fitted.len();
    let k_full = peek_rows.len();
    // Allocation order: the focused table first, then visual order.
    // 0 = needs, 1 = pair (or running when stacked), 2 = peek (or
    // limits when stacked).
    let focused_index = match focused {
        Pane::NeedsYou => 0,
        Pane::Agents | Pane::Limits => 1,
        Pane::Peek => 2,
    };
    if side {
        // 0 = needs, 1 = pair, 2 = peek.
        let d_pair = if focused == Pane::Limits { d_p } else { 0 };
        // Every list keeps a body floor of rows: four at the wide
        // width, three below it. The floor rides beside the detail
        // row, so the focused table keeps its detail line without
        // dropping a body row. Unfocused tables claim their floors
        // before any wants grow, so shrinking room comes out of
        // Peek (and the empty space) first, never below its minimum.
        let body_floor = if wide { 4usize } else { 3usize };
        let wants = [
            (n_full + d_n, body_floor + d_n, 4usize),
            (r_full.max(l_full) + d_pair, body_floor + d_pair, 4usize),
            (
                k_full,
                if focused == Pane::Peek && peek_drawn {
                    1
                } else {
                    0
                },
                if peek_drawn { 3 } else { 0 },
            ),
        ];
        // Focused table first.
        let mut alloc_order = vec![focused_index.min(2)];
        for index in 0..3 {
            if index != alloc_order[0] {
                alloc_order.push(index);
            }
        }
        let ordered: Vec<(usize, usize, usize)> = alloc_order.iter().map(|&i| wants[i]).collect();
        let (caps, takes) = share(body, &ordered);
        let mut cap_of = [0usize; 3];
        let mut take_of = [0usize; 3];
        for (pos, &index) in alloc_order.iter().enumerate() {
            cap_of[index] = caps[pos];
            take_of[index] = takes[pos];
        }
        let (n_cap, p_cap, k_cap) = (cap_of[0], cap_of[1], cap_of[2]);
        // The Limits overlay keeps the side-by-side pair (Running
        // now stays drawn) and re-windows the Limits side from the
        // first hidden row, with the Esc hint on its border: the
        // below-the-fold rows read in place with j/k scroll.
        assemble_pair_tables(
            frame,
            state,
            ascii,
            width,
            pair_left,
            &spec_n,
            need_fitted,
            cursor,
            detail_n,
            d_n,
            n_cap,
            take_of[0],
            &spec_r,
            run_fitted,
            run_selected,
            fold_label,
            hidden_ended,
            &spec_l,
            lim_fitted,
            detail_l,
            d_p,
            p_cap,
            take_of[1],
            peek_drawn,
            k_cap,
            take_of[2],
            &peek_rows,
            peek_head,
            peek_scroll,
            peek_following,
        );
    } else {
        // Stacked: needs, running, limits; peek never draws below 120.
        let wants = [
            (n_full + d_n, 2usize, 4usize),
            (r_full, 1usize, 4usize),
            // The focused Limits table keeps a row for its detail
            // line to name; unfocused it collapses first.
            (
                l_full + d_p,
                if focused == Pane::Limits {
                    1usize + d_p
                } else {
                    0usize
                },
                4usize,
            ),
        ];
        let focus_pos = match focused {
            Pane::NeedsYou => 0,
            Pane::Agents => 1,
            _ => 2,
        };
        let mut alloc_order = vec![focus_pos];
        for index in 0..3 {
            if index != alloc_order[0] {
                alloc_order.push(index);
            }
        }
        let ordered: Vec<(usize, usize, usize)> = alloc_order.iter().map(|&i| wants[i]).collect();
        let (caps, takes) = share(body, &ordered);
        let mut cap_of = [0usize; 3];
        let mut take_of = [0usize; 3];
        for (pos, &index) in alloc_order.iter().enumerate() {
            cap_of[index] = caps[pos];
            take_of[index] = takes[pos];
        }
        assemble_stacked_tables(
            frame,
            state,
            ascii,
            &spec_n,
            need_fitted,
            cursor,
            detail_n,
            d_n,
            cap_of[0],
            take_of[0],
            &spec_r,
            run_fitted,
            run_selected,
            fold_label,
            hidden_ended,
            cap_of[1],
            take_of[1],
            &spec_l,
            lim_fitted,
            detail_l,
            d_p,
            cap_of[2],
            take_of[2],
        );
    }
}

/// Assemble the side-by-side pair tables into the frame body.
#[allow(clippy::too_many_arguments)]
fn assemble_pair_tables(
    frame: &mut HomeFrame,
    state: &HomeState,
    ascii: bool,
    width: usize,
    pair_left: usize,
    spec_n: &crate::ledger::Spec,
    need_fitted: Vec<FittedRow>,
    cursor: usize,
    detail_n: Option<FittedRow>,
    d_n: usize,
    n_cap: usize,
    n_take: usize,
    spec_r: &crate::ledger::Spec,
    run_fitted: Vec<FittedRow>,
    run_selected: Option<usize>,
    fold_label: String,
    hidden_ended: usize,
    spec_l: &crate::ledger::Spec,
    lim_fitted: Vec<FittedRow>,
    detail_l: Option<FittedRow>,
    d_p: usize,
    p_cap: usize,
    p_take: usize,
    peek_drawn: bool,
    k_cap: usize,
    k_take: usize,
    peek_rows: &[Vec<CellSeg>],
    peek_head: Option<usize>,
    peek_scroll: usize,
    peek_following: bool,
) {
    use crate::table::header_row;
    let focused = state.focus;
    // The freed row when a table shares its bottom row with the
    // table below: the upper table already fits, so only the lower
    // table can use it. The takes still sum inside the body, so no
    // row is dropped and none overflows.
    let mut pair_extra = 0usize;
    // Needs table (full width). A hidden table draws nothing: its
    // title stays empty so the focus probe skips it. A starved table
    // draws its chrome only, with the scroll label naming the rows
    // it could not show. An empty bottom border is shared with the
    // pair top below; a labeled one keeps its row and the pair opens
    // detached, so the counts never lose their border.
    let mut share_needs = false;
    if n_take == 0 {
        frame.needs_title.clear();
        frame.needs_heavy = false;
    } else {
        let (need_rows, above_n, below_n) = window_capped(
            &need_fitted,
            (!need_fitted.is_empty()).then_some(cursor),
            n_cap.saturating_sub(d_n),
            1,
        );
        let need_selected = if focused == Pane::NeedsYou {
            run_selected_index(&need_rows, &need_fitted, cursor)
        } else {
            None
        };
        let need_detail = if d_n > 0 && n_cap > 0 { detail_n } else { None };
        let need_labels = vec![hidden_marker(above_n + below_n)];
        share_needs = p_take > 0 && need_labels.iter().all(|label| label.is_empty());
        if share_needs {
            pair_extra = 1;
        }
        let need_header = header_row(
            &spec_n.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
            &spec_n.widths,
            &spec_n.aligns,
            ascii,
        );
        frame.body.extend(assemble_table(
            &frame.needs_title,
            &spec_n.widths,
            need_header,
            focused == Pane::NeedsYou,
            focused == Pane::NeedsYou,
            TableTag::Needs,
            need_rows,
            need_selected,
            need_detail,
            &need_labels,
            share_needs,
            ascii,
        ));
    }
    // Pair content caps: both sides share the cap. A hidden pair
    // draws nothing; a starved pair draws its chrome only, with the
    // scroll labels naming the rows it could not show.
    let mut peek_extra = 0usize;
    let mut share_pair = false;
    if p_take == 0 {
        frame.agents_title.clear();
        frame.agents_heavy = false;
        frame.limits_title.clear();
        frame.limits_heavy = false;
    } else {
        let rows_cap = p_cap
            .saturating_sub(if focused == Pane::Limits && d_p > 0 {
                1
            } else {
                0
            })
            .saturating_add(pair_extra);
        let (run_rows, above_r, below_r) = window_capped(
            &run_fitted,
            run_selected.filter(|_| !run_fitted.is_empty()),
            rows_cap,
            1,
        );
        // The open Limits overlay shows exactly the hidden
        // remainder: the cap is the pair rows beside the rows the
        // closed pair already showed, and the window starts on the
        // cursor row (the first hidden row at open, j/k from there
        // without ever scrolling past it). The window helper ends
        // its window on the cursor, so the call aims past it by the
        // window size. Closed, the side windows from the top with
        // the pair cap as before.
        let open_first = state
            .limits_open_first
            .min(lim_fitted.len().saturating_sub(1));
        let lim_cap = if state.limits_overlay && focused == Pane::Limits {
            rows_cap.min(lim_fitted.len().saturating_sub(open_first))
        } else {
            rows_cap
        };
        let lim_cursor =
            if state.limits_overlay && focused == Pane::Limits && !lim_fitted.is_empty() {
                Some(
                    (state.limits_cursor + lim_cap)
                        .saturating_sub(1)
                        .min(lim_fitted.len() - 1),
                )
            } else {
                None
            };
        let (lim_rows, above_l, below_l) = window_capped(&lim_fitted, lim_cursor, lim_cap, 1);
        let right_detail = if focused == Pane::Limits && p_cap > 0 {
            detail_l
        } else {
            None
        };
        // An empty pair bottom border is shared with the peek top
        // below; a labeled one keeps its row and peek opens
        // detached, so the fold and hidden counts keep their border.
        // The Running-now side reads its own marker: its footer
        // names the folded rows too, while Limits keeps the
        // directional counts.
        share_pair = peek_drawn
            && k_take > 0
            && fold_label.is_empty()
            && hidden_marker(above_r + below_r + hidden_ended).is_empty()
            && scroll_label(above_l, below_l).is_empty();
        if share_pair {
            peek_extra = 1;
        }
        assemble_pair_sides(
            frame,
            state,
            ascii,
            pair_left,
            share_needs,
            spec_r,
            run_fitted,
            run_selected,
            fold_label,
            hidden_ended,
            run_rows,
            above_r,
            below_r,
            spec_l,
            right_detail,
            lim_rows,
            above_l,
            below_l,
            share_pair,
        );
    }
    // Peek pane below the pair. The rows arrive unscrolled (title
    // plus the full body) with the offset alongside: the frame
    // windows them to the rows left under the lists, where the
    // visible height is known. The effective offset clamps into the
    // visible window, so the end state fills the pane instead of
    // leaving one tail line over blank rows; above plus drawn plus
    // below still equals the whole document.
    if peek_drawn && k_take > 0 {
        let visible_k = k_cap.saturating_add(peek_extra);
        frame.peek_visible = visible_k;
        // The offset usually arrives window-clamped from the scroll
        // keys, but a parked `G` tail request lands as past-the-end
        // while its retarget fetch is in flight, and a shrunk
        // document or a smaller pane overshoots too: the shared
        // windowing clamps into the visible window here so the end
        // state fills the pane instead of drawing no rows. Above
        // plus drawn plus below still equals the whole document. A
        // window opening on an entry separator yields to the next
        // row, so the box keeps its one rule; a starved pane keeps
        // its newest entry in the underline's place instead.
        let window = crate::peek::window_body(
            peek_scroll,
            peek_rows.len(),
            visible_k,
            peek_head,
            &|row| crate::peek::is_rule_row(&peek_rows[row]),
            peek_following,
        );
        let (eff_scroll, end, below_k, skip_rule) =
            (window.first, window.end, window.below, window.skip_rule);
        let rows: Vec<Vec<CellSeg>> = peek_rows[eff_scroll..end].to_vec();
        // `following` shows at the fresh top and with the tail
        // visible: the rewrite applies only once the offset leaves
        // the top, so a retarget fetch landing at zero reads
        // following until the person scrolls. A held pane keeps its
        // paused word anywhere (the helper rewrites only the
        // following suffix).
        if below_k != 0 && eff_scroll != 0 {
            frame.peek_title = words::peek_scrolled_title(&frame.peek_title, eff_scroll);
        }
        let bottom_label = scroll_label(eff_scroll, below_k);
        push_peek_table(
            frame,
            rows,
            bottom_label,
            focused == Pane::Peek,
            width,
            share_pair,
            share_pair.then(|| pair_left.saturating_sub(1)),
            ascii,
            skip_rule,
        );
    } else {
        frame.peek_title.clear();
        frame.peek_heavy = false;
    }
}

#[allow(clippy::too_many_arguments)]
fn assemble_pair_sides(
    frame: &mut HomeFrame,
    state: &HomeState,
    ascii: bool,
    pair_left: usize,
    attached_top: bool,
    spec_r: &crate::ledger::Spec,
    run_fitted: Vec<FittedRow>,
    run_selected: Option<usize>,
    fold_label: String,
    hidden_ended: usize,
    run_rows: Vec<FittedRow>,
    above_r: usize,
    below_r: usize,
    spec_l: &crate::ledger::Spec,
    right_detail: Option<FittedRow>,
    lim_rows: Vec<FittedRow>,
    above_l: usize,
    below_l: usize,
    omit_bottom: bool,
) {
    use crate::table::header_row;
    let focused = state.focus;
    let run_selected_idx = if focused == Pane::Agents || focused == Pane::Peek {
        run_selected_index(&run_rows, &run_fitted, run_selected.unwrap_or(usize::MAX))
    } else {
        None
    };
    let left_header = header_row(
        &spec_r.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
        &spec_r.widths,
        &spec_r.aligns,
        ascii,
    );
    let right_header = header_row(
        &spec_l.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
        &spec_l.widths,
        &spec_l.aligns,
        ascii,
    );
    let left_detail = None;
    // The fold label spans the left side to the shared junction
    // (the capping rule cuts it with `…` past the junction, never
    // to the first column); the hidden-rows marker on the same side
    // joins the fold label instead of squeezing beside it. The
    // marker counts the folded-ended rows too, so the folded line
    // reads as hidden.
    let hidden_r = hidden_marker(above_r + below_r + hidden_ended);
    let left_labels: Vec<String> = match (fold_label.is_empty(), hidden_r.is_empty()) {
        (true, true) => Vec::new(),
        (false, true) => vec![fold_label],
        (true, false) => vec![hidden_r],
        (false, false) => vec![format!("{fold_label}  {hidden_r}")],
    };
    // The open Limits overlay names its scroll counts with the Esc
    // hint in one label, so the counts span the full side instead of
    // cutting at the next segment edge.
    let right_labels: Vec<String> = if state.limits_overlay && focused == Pane::Limits {
        match scroll_label(above_l, below_l) {
            scroll if scroll.is_empty() => vec!["Esc close".to_string()],
            scroll => vec![format!("{scroll}  Esc close")],
        }
    } else {
        vec![scroll_label(above_l, below_l)]
    };
    frame.body.extend(assemble_pair(
        &frame.agents_title,
        &spec_r.widths,
        &left_header,
        focused == Pane::Agents,
        focused == Pane::Agents,
        run_rows,
        run_selected_idx,
        left_detail,
        &left_labels,
        &frame.limits_title,
        &spec_l.widths,
        &right_header,
        focused == Pane::Limits,
        focused == Pane::Limits,
        lim_rows,
        None,
        right_detail,
        &right_labels,
        pair_left,
        attached_top,
        omit_bottom,
        ascii,
    ));
}

/// Assemble the stacked tables into the frame body.
#[allow(clippy::too_many_arguments)]
fn assemble_stacked_tables(
    frame: &mut HomeFrame,
    state: &HomeState,
    ascii: bool,
    spec_n: &crate::ledger::Spec,
    need_fitted: Vec<FittedRow>,
    cursor: usize,
    detail_n: Option<FittedRow>,
    d_n: usize,
    n_cap: usize,
    n_take: usize,
    spec_r: &crate::ledger::Spec,
    run_fitted: Vec<FittedRow>,
    run_selected: Option<usize>,
    fold_label: String,
    hidden_ended: usize,
    r_cap: usize,
    r_take: usize,
    spec_l: &crate::ledger::Spec,
    lim_fitted: Vec<FittedRow>,
    detail_l: Option<FittedRow>,
    d_p: usize,
    l_cap: usize,
    l_take: usize,
) {
    use crate::table::header_row;
    let focused = state.focus;
    // A hidden table draws nothing: its title stays empty so the
    // focus probe skips it. A starved table draws its chrome only,
    // with the scroll label naming the rows it could not show.
    if n_take == 0 {
        frame.needs_title.clear();
        frame.needs_heavy = false;
    } else {
        let (need_rows, above_n, below_n) = window_capped(
            &need_fitted,
            (!need_fitted.is_empty()).then_some(cursor),
            n_cap.saturating_sub(d_n),
            1,
        );
        let need_selected = if focused == Pane::NeedsYou {
            run_selected_index(&need_rows, &need_fitted, cursor)
        } else {
            None
        };
        let need_header = header_row(
            &spec_n.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
            &spec_n.widths,
            &spec_n.aligns,
            ascii,
        );
        frame.body.extend(assemble_table(
            &frame.needs_title,
            &spec_n.widths,
            need_header,
            focused == Pane::NeedsYou,
            focused == Pane::NeedsYou,
            TableTag::Needs,
            need_rows,
            need_selected,
            if d_n > 0 && n_cap > 0 { detail_n } else { None },
            &[hidden_marker(above_n + below_n)],
            false,
            ascii,
        ));
    }
    if r_take == 0 {
        frame.agents_title.clear();
        frame.agents_heavy = false;
    } else {
        let (run_rows, above_r, below_r) = window_capped(
            &run_fitted,
            run_selected.filter(|_| !run_fitted.is_empty()),
            r_cap,
            1,
        );
        let run_selected_idx = if focused == Pane::Agents || focused == Pane::Peek {
            run_selected_index(&run_rows, &run_fitted, run_selected.unwrap_or(usize::MAX))
        } else {
            None
        };
        let run_header = header_row(
            &spec_r.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
            &spec_r.widths,
            &spec_r.aligns,
            ascii,
        );
        // The fold label spans the table to the edge (cutting with
        // `…` past it, never to the first column); the hidden-rows
        // marker joins it instead of squeezing beside it. The marker
        // counts the folded-ended rows too, so the folded line reads
        // as hidden.
        let hidden_r = hidden_marker(above_r + below_r + hidden_ended);
        let run_labels: Vec<String> = match (fold_label.is_empty(), hidden_r.is_empty()) {
            (true, true) => Vec::new(),
            (false, true) => vec![fold_label],
            (true, false) => vec![hidden_r],
            (false, false) => vec![format!("{fold_label}  {hidden_r}")],
        };
        frame.body.extend(assemble_table(
            &frame.agents_title,
            &spec_r.widths,
            run_header,
            focused == Pane::Agents,
            focused == Pane::Agents,
            TableTag::Agents,
            run_rows,
            run_selected_idx,
            None,
            &run_labels,
            false,
            ascii,
        ));
    }
    if l_take == 0 {
        frame.limits_title.clear();
        frame.limits_heavy = false;
    } else {
        let rows_cap = l_cap.saturating_sub(if focused == Pane::Limits && d_p > 0 {
            1
        } else {
            0
        });
        // The focused stacked pane scrolls from the Limits cursor
        // like the overlay does, so j/k reaches every hidden row;
        // unfocused it windows from the top as before.
        let lim_cursor = (focused == Pane::Limits && !lim_fitted.is_empty())
            .then(|| state.limits_cursor.min(lim_fitted.len() - 1));
        let (lim_rows, above_l, below_l) = window_capped(&lim_fitted, lim_cursor, rows_cap, 1);
        let lim_header = header_row(
            &spec_l.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
            &spec_l.widths,
            &spec_l.aligns,
            ascii,
        );
        frame.body.extend(assemble_table(
            &frame.limits_title,
            &spec_l.widths,
            lim_header,
            focused == Pane::Limits,
            focused == Pane::Limits,
            TableTag::Limits,
            lim_rows,
            None,
            if focused == Pane::Limits && l_cap > 0 {
                detail_l
            } else {
                None
            },
            &[scroll_label(above_l, below_l)],
            false,
            ascii,
        ));
    }
}

/// Map a full-list cursor position onto the windowed rows: the
/// display index of the cursor row inside the window, or `None` when
/// the window hides it (only at absurd heights, where the bottom
/// border still names the hidden count).
fn run_selected_index(shown: &[FittedRow], full: &[FittedRow], cursor: usize) -> Option<usize> {
    if cursor == usize::MAX || full.is_empty() {
        return None;
    }
    let target = full.get(cursor)?;
    shown.iter().position(|row| row == target)
}

/// Push the peek pane: the top border with its title, the
/// underline, the windowed rows in one bordered column, and the
/// bottom border closing the box like every other pane. The rows
/// arrive pre-cut to the frame width, so the box re-cuts them to
/// its inner width with the shared marker. Under the pair the pane
/// opens attached, sharing the pair's bottom row instead of hanging
/// another border under it; the shared junction column the pair
/// splits on reads `┴` on that row (`+` in ASCII), closing the pair
/// above. Title text wins over the stamp, so a title reaching the
/// split keeps its character.
/// Columns the peek box keeps for its borders and padding: body
/// rows lay out at the frame width minus this, so a wrapped row fits
/// the pane instead of losing its tail to the box cut marker. The
/// draw path lays out at this inner width; the frame fits to it.
pub const PEEK_BOX_CHROME: usize = 4;

#[allow(clippy::too_many_arguments)]
fn push_peek_table(
    frame: &mut HomeFrame,
    rows: Vec<Vec<CellSeg>>,
    bottom_label: String,
    hot: bool,
    width: usize,
    attached: bool,
    junction: Option<usize>,
    ascii: bool,
    skip_rule: bool,
) {
    use crate::table::{
        body_row_spans, bottom_border, stamp_junction, top_border, top_border_attached, underline,
    };
    let outer = width;
    let widths = vec![outer.saturating_sub(PEEK_BOX_CHROME)];
    let title = frame.peek_title.clone();
    let (mut top, marks) = if attached {
        top_border_attached(&title, &widths, hot, ascii)
    } else {
        top_border(&title, &widths, hot, ascii)
    };
    if let Some(column) = junction.filter(|_| attached) {
        top = stamp_junction(&top, column, hot, ascii);
    }
    // The follow word reads its tone: `following` ok, a parked
    // `scrolled` warn; the held word stays text. A cut title loses
    // its suffix to the marker, so the span only reads when the
    // finished border line still carries the words.
    let title_tone = if hot { Tone::Accent } else { Tone::Text };
    let mut chrome_spans: Vec<ToneSpan> = Vec::new();
    if let Some(&(mstart, mend)) = marks.first() {
        let suffix =
            follow_suffix_cols(&top).filter(|(start, end, _)| *start >= mstart && *end <= mend);
        match suffix {
            Some((start, end, tone)) => {
                chrome_spans.extend(ToneSpan::of(mstart, start, title_tone));
                chrome_spans.extend(ToneSpan::of(start, end, tone));
            }
            None => {
                chrome_spans.extend(ToneSpan::of(mstart, mend, title_tone));
            }
        }
    }
    frame.body.push(BodyLine::full(BodyHalf {
        text: top,
        tone: if hot { Tone::Accent } else { Tone::Border },
        spans: chrome_spans,
        role: LineRole::Title,
        hot,
        selected: false,
        dim: false,
        table: TableTag::Peek,
    }));
    // A starved pane with no body budget shows the newest entry in
    // the rule row's place instead of a marker-only pane: the entry
    // names the live tail where the marker only counted it.
    if !skip_rule {
        frame.body.push(BodyLine::full(BodyHalf {
            text: underline(&widths, hot, ascii),
            tone: if hot { Tone::Accent } else { Tone::Border },
            spans: Vec::new(),
            role: LineRole::Rule,
            hot,
            selected: false,
            dim: false,
            table: TableTag::Peek,
        }));
    }
    for row in rows {
        // Rules span the box inner width exactly: rebuilding them
        // here keeps the cut marker for real text, never for chrome.
        let cells = if crate::peek::is_rule_row(&row) {
            let glyph = if ascii { "-" } else { "\u{2500}" };
            vec![CellSeg::plain(glyph.repeat(widths[0]), Tone::Dim)]
        } else {
            row
        };
        let (text, spans) = body_row_spans(
            &[cells],
            &widths,
            &[Align::Left],
            &[crate::table::Cut::Right],
            ascii,
        );
        frame.body.push(BodyLine::full(BodyHalf {
            text,
            tone: Tone::Text,
            spans,
            role: LineRole::Row,
            hot,
            selected: false,
            dim: false,
            table: TableTag::Peek,
        }));
    }
    let (bottom, marks) = bottom_border(&[bottom_label.as_str()], &widths, hot, ascii);
    frame.body.push(BodyLine::full(BodyHalf {
        text: bottom,
        tone: if hot { Tone::Accent } else { Tone::Border },
        spans: title_spans(marks, false),
        role: LineRole::Border,
        hot,
        selected: false,
        dim: false,
        table: TableTag::Peek,
    }));
}
/// Split the builder title row from its body rows, shifting the
/// cursor display index past the removed title.
fn split_title(
    rows: Vec<(String, Tone)>,
    cursor: Option<usize>,
) -> (String, Vec<(String, Tone)>, Option<usize>) {
    let mut rows = rows;
    if rows.is_empty() {
        return (String::new(), rows, None);
    }
    let title = rows.remove(0).0;
    let cursor = cursor
        .and_then(|c| c.checked_sub(1))
        .filter(|c| *c < rows.len());
    (title, rows, cursor)
}

/// Map a full-list cursor onto the windowed rows: the display index
/// of the cursor row inside the window, or `None` outside focus or
/// the window.
fn selected_in(
    shown: &[FittedRow],
    full: &[FittedRow],
    cursor: Option<usize>,
    focused: bool,
) -> Option<usize> {
    if !focused {
        return None;
    }
    let cursor = cursor?;
    run_selected_index(shown, full, cursor)
}

/// Whole-tone rows as unspanned fitted rows: the narrow tiers keep
/// their one tone per row and the painter shares one model.
fn fitted_plain(rows: Vec<(String, Tone)>) -> Vec<FittedRow> {
    rows.into_iter()
        .map(|(text, tone)| FittedRow {
            text,
            tone,
            spans: Vec::new(),
            dim: false,
        })
        .collect()
}

/// The narrow Home (below 60 columns): the unboxed Needs-you and
/// Running-now rows the narrow-width ticket owns, the Limits ledger
/// table below them, and no peek pane. Rows never carry a mark: the
/// draw path reverses the cursor row instead.
#[allow(clippy::too_many_arguments)]
fn narrow_frame(
    frame: &mut HomeFrame,
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    ascii: bool,
    width: usize,
    height: u16,
) {
    let now = snapshot
        .and_then(|doc| doc.fleet_header.as_ref())
        .and_then(|header| header.now);
    let body = (height as usize).saturating_sub(frame.header.len() + 1);
    let focused = state.focus;
    let Some(doc) = snapshot else {
        // Before the first read the narrow panes read their failure
        // rows, like the ledger tables do.
        push_narrow_block(
            frame,
            TableTag::Needs,
            words::NEEDS_YOU_TITLE,
            focused == Pane::NeedsYou,
            vec![(words::LIST_FAILED.to_string(), Tone::Err)],
            None,
            width,
            ascii,
        );
        push_narrow_block(
            frame,
            TableTag::Agents,
            words::AGENTS_TITLE,
            focused == Pane::Agents,
            vec![(words::AGENTS_FAILED.to_string(), Tone::Err)],
            None,
            width,
            ascii,
        );
        return;
    };
    // Needs-you keeps every head line; detail compacts to the cursor
    // item when the full detail would overflow the visible rows.
    // Narrow rows read two lines (ref, kind and age first, the
    // title second), so the window steps whole rows.
    let (full, full_cursor) = needs_body(state, doc, now, ascii, false, true);
    let (compact, compact_cursor) = needs_body(state, doc, now, ascii, true, true);
    let (need_rows, need_cursor) = if full.len() <= body {
        (full, full_cursor)
    } else {
        (compact, compact_cursor)
    };
    let (need_title, need_rows, need_cursor) = split_title(need_rows, need_cursor);
    let (agent_rows, agent_cursor) = agents_body(state, doc, selected, now, ascii, true);
    let (agent_title, agent_rows, agent_cursor) = split_title(agent_rows, agent_cursor);
    // The Limits ledger table below the lists.
    let spec_l = crate::ledger::limits_spec(width, false);
    let lim_unfitted = crate::limits::table_rows(doc, ascii, false);
    let lim_fitted: Vec<FittedRow> = lim_unfitted
        .iter()
        .map(|row| fit_limit_row(row, &spec_l, false, width, ascii))
        .collect();
    let lim_detail = if focused == Pane::Limits {
        narrow_lim_detail(doc, width, ascii)
    } else {
        None
    };
    // Sizing cascade: needs, running, limits.
    let d_l = usize::from(lim_detail.is_some());
    // The folded-ended rows never reach the narrow Running-now rows,
    // and the narrow path draws no fold label, so the title marker
    // counts them: without it the folded line would hide silently.
    let hidden_ended = if state.fold_ended {
        ended_count(doc)
    } else {
        0
    };
    let wants = [
        (need_rows.len(), 2usize, 2usize),
        (agent_rows.len(), 2usize, 2usize),
        // A focused Limits pane keeps a row for its detail line to
        // name (like the stacked tier), so j/k always has a row to
        // move from; unfocused it collapses first.
        (
            lim_fitted.len() + d_l,
            if focused == Pane::Limits { 1 + d_l } else { 0 },
            4usize,
        ),
    ];
    let mut alloc_order = vec![match focused {
        Pane::NeedsYou => 0,
        Pane::Agents => 1,
        _ => 2,
    }];
    for index in 0..3 {
        if index != alloc_order[0] {
            alloc_order.push(index);
        }
    }
    let ordered: Vec<(usize, usize, usize)> = alloc_order.iter().map(|&i| wants[i]).collect();
    let (caps, takes) = share(body, &ordered);
    let mut cap_of = [0usize; 3];
    let mut take_of = [0usize; 3];
    for (pos, &index) in alloc_order.iter().enumerate() {
        cap_of[index] = caps[pos];
        take_of[index] = takes[pos];
    }
    // A hidden list draws nothing: its title stays empty so the
    // focus probe skips it. A starved list draws its title with
    // whatever rows fit its cap.
    if take_of[0] == 0 {
        frame.needs_title.clear();
        frame.needs_heavy = false;
    } else {
        // Narrow Needs-you rows run two lines each, so the window
        // steps whole rows and never parts a title from its head.
        let (need_shown, above_n, below_n) = window_capped(&need_rows, need_cursor, cap_of[0], 2);
        // A windowed list names its hidden rows in its title, so no
        // row is ever dropped silently on the narrow path either.
        let label_n = hidden_marker(above_n + below_n);
        let need_title = if label_n.is_empty() {
            need_title
        } else {
            format!("{need_title} {label_n}")
        };
        let need_sel = selected_in(
            &fitted_plain(need_shown.clone()),
            &fitted_plain(need_rows.clone()),
            need_cursor,
            focused == Pane::NeedsYou,
        );
        push_narrow_block(
            frame,
            TableTag::Needs,
            &need_title,
            focused == Pane::NeedsYou,
            need_shown,
            need_sel,
            width,
            ascii,
        );
    }
    if take_of[1] == 0 {
        frame.agents_title.clear();
        frame.agents_heavy = false;
    } else {
        let (agent_shown, above_a, below_a) =
            window_capped(&agent_rows, agent_cursor, cap_of[1], 2);
        // A windowed list names its hidden rows in its title, so no
        // row is ever dropped silently on the narrow path either.
        // The marker counts the folded-ended rows too, which never
        // reach these rows and draw no fold label here.
        let label_a = hidden_marker(above_a + below_a + hidden_ended);
        let agent_title = if label_a.is_empty() {
            agent_title
        } else {
            format!("{agent_title} {label_a}")
        };
        let agent_sel = selected_in(
            &fitted_plain(agent_shown.clone()),
            &fitted_plain(agent_rows.clone()),
            agent_cursor,
            focused == Pane::Agents,
        );
        push_narrow_block(
            frame,
            TableTag::Agents,
            &agent_title,
            focused == Pane::Agents,
            agent_shown,
            agent_sel,
            width,
            ascii,
        );
    }
    // Limits takes the rest, windowed from the cursor while
    // focused so j/k reaches every hidden row, from the top
    // otherwise. A hidden table draws nothing; a starved table
    // draws its chrome only, with the scroll label naming the rows
    // it could not show.
    if take_of[2] == 0 {
        frame.limits_title.clear();
        frame.limits_heavy = false;
    } else {
        let lim_cap = cap_of[2].saturating_sub(d_l);
        let narrow_cursor = (focused == Pane::Limits && !lim_fitted.is_empty())
            .then(|| state.limits_cursor.min(lim_fitted.len() - 1));
        let (lim_shown, above_l, below_l) = window_capped(&lim_fitted, narrow_cursor, lim_cap, 1);
        frame.limits_title = words::LIMITS_TITLE.to_string();
        frame.limits_heavy = focused == Pane::Limits;
        let hot = focused == Pane::Limits;
        let header = crate::table::header_row(
            &spec_l.headers.iter().map(|h| h as &str).collect::<Vec<_>>(),
            &spec_l.widths,
            &spec_l.aligns,
            ascii,
        );
        frame.body.extend(assemble_table(
            words::LIMITS_TITLE,
            &spec_l.widths,
            header,
            hot,
            hot,
            TableTag::Limits,
            lim_shown,
            None,
            if d_l > 0 && cap_of[2] > 0 {
                lim_detail
            } else {
                None
            },
            &[scroll_label(above_l, below_l)],
            false,
            ascii,
        ));
    }
}

/// The Limits detail line for the narrow pane: the `so_what`
/// sentences, so the focused foot still names them.
fn narrow_lim_detail(doc: &Snapshot, width: usize, ascii: bool) -> Option<FittedRow> {
    let sentences = crate::limits::detail_sentences(doc);
    if sentences.is_empty() {
        return None;
    }
    let (text, spans) = crate::table::body_row_spans(
        &[vec![crate::table::CellSeg::plain(
            sentences.join("  "),
            Tone::Dim,
        )]],
        &[width.saturating_sub(4)],
        &[Align::Left],
        &[Cut::Right],
        ascii,
    );
    Some(FittedRow {
        text,
        tone: Tone::Dim,
        spans,
        dim: false,
    })
}

/// Push one narrow unboxed block: the title, the heavy rule while
/// focused, and the rows.
#[allow(clippy::too_many_arguments)]
fn push_narrow_block(
    frame: &mut HomeFrame,
    tag: TableTag,
    title: &str,
    hot: bool,
    rows: Vec<(String, Tone)>,
    selected: Option<usize>,
    width: usize,
    ascii: bool,
) {
    // The narrow tiers stay whole-tone (the narrow-width ticket owns
    // their per-cell pass): rows convert to unspanned fitted rows at
    // the boundary, so the painter shares one model.
    let rows: Vec<FittedRow> = rows
        .into_iter()
        .map(|(text, tone)| FittedRow {
            text,
            tone,
            spans: Vec::new(),
            dim: false,
        })
        .collect();
    frame.body.push(BodyLine::full(BodyHalf {
        text: title.to_string(),
        tone: Tone::Text,
        spans: Vec::new(),
        role: LineRole::Title,
        hot,
        selected: false,
        dim: false,
        table: tag,
    }));
    if hot {
        frame.body.push(BodyLine::full(BodyHalf {
            text: focus_rule(width, ascii),
            tone: Tone::Accent,
            spans: Vec::new(),
            role: LineRole::Rule,
            hot,
            selected: false,
            dim: false,
            table: tag,
        }));
    }
    for (index, row) in rows.into_iter().enumerate() {
        frame.body.push(BodyLine::full(BodyHalf {
            text: row.text,
            tone: row.tone,
            spans: row.spans,
            role: LineRole::Row,
            hot,
            selected: selected == Some(index),
            dim: row.dim,
            table: tag,
        }));
    }
    match tag {
        TableTag::Needs => {
            frame.needs_title = title.to_string();
            frame.needs_heavy = hot;
        }
        TableTag::Agents => {
            frame.agents_title = title.to_string();
            frame.agents_heavy = hot;
        }
        TableTag::Limits => {
            frame.limits_title = title.to_string();
            frame.limits_heavy = hot;
        }
        TableTag::Peek => {
            frame.peek_title = title.to_string();
            frame.peek_heavy = hot;
        }
    }
}

/// The Home screen lines at a size: title, verdict, chips, the
/// pipeline strip, data-problem lines, the ledger tables and the
/// hint bar. The help overlay replaces the panes while open. Panes
/// sit side by side from 80 columns up and stack below that; the
/// header rows and the hint bar stay fixed while a pane scrolls under
/// its cursor.
#[allow(clippy::too_many_arguments)]
pub fn home_lines(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    ascii: bool,
    peek: &[Vec<CellSeg>],
    highlight: &str,
    coloured: bool,
) -> Vec<String> {
    // The unscrolled print keeps the legacy following window,
    // like every caller without a head index below.
    home_lines_with_scroll(
        state, snapshot, selected, age_s, outage, width, height, ascii, peek, 0, true, highlight,
        coloured,
    )
}

/// The Home screen lines with the peek pane's scroll offset, like
/// [`home_frame_with_scroll`]: the offset joins the windowed above
/// count so the bottom border names every hidden row. The caller
/// also names the pane's follow state, so a paused print holds its
/// row instead of snapping onto the tail, exactly like the frame.
#[allow(clippy::too_many_arguments)]
pub fn home_lines_with_scroll(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    ascii: bool,
    peek: &[Vec<CellSeg>],
    peek_scroll: usize,
    peek_following: bool,
    highlight: &str,
    coloured: bool,
) -> Vec<String> {
    if breakpoint(width, height) == Breakpoint::TooSmall {
        return vec![words::too_small_line(width, height)];
    }
    // The text flattening carries no style: matched spans are
    // styled in the draw path from the threaded query, so the
    // plain print stays clean while the screen highlights. The flat
    // print pins nothing itself: it reads the window the offset and
    // the follow state name, like every caller without a head index.
    home_frame_with_scroll(
        state,
        snapshot,
        selected,
        age_s,
        outage,
        width,
        height,
        ascii,
        peek,
        None,
        peek_scroll,
        peek_following,
        highlight,
        coloured,
    )
    .flatten()
}

/// The Home screen lines for `--plain`: the one frame assembly at
/// print width without the hint bar, so a one-shot print names no
/// keys. The hint is omitted by construction, never by comparing
/// against the key table afterwards.
pub fn home_plain_lines(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    ascii: bool,
    coloured: bool,
) -> Vec<String> {
    home_plain_lines_at_width(
        state, snapshot, selected, age_s, outage, 80, ascii, coloured,
    )
}

/// The `--plain` assembly at one width: the sweep compares the tall
/// live frame against this at every spec width, so the one-shot
/// print matches the screen wherever it fits.
#[allow(clippy::too_many_arguments)]
pub fn home_plain_lines_at_width(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    ascii: bool,
    coloured: bool,
) -> Vec<String> {
    home_frame(
        state,
        snapshot,
        selected,
        age_s,
        outage,
        width,
        u16::MAX,
        ascii,
        &[],
        "",
        coloured,
    )
    .flatten_without_hint()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::keys::hint_text;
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

    /// One plain probe row standing in for a laid-out peek row: focus
    /// and sweep tests size emptiness and counts, never tones, which
    /// the frame tests pin.
    fn prow(text: &str) -> Vec<CellSeg> {
        vec![CellSeg::plain(text.to_string(), Tone::Text)]
    }

    /// One laid-out peek document whose newest entry wraps: the
    /// head row carries the time and kind, continuations behind it.
    /// The frame test pins the one-row window below onto this head.
    fn wrapping_peek(following: bool) -> (Vec<Vec<CellSeg>>, Option<usize>) {
        use crate::model::{PeekDoc, PeekLine};
        let lines = vec![
            PeekLine {
                at: "19:40:00".to_string(),
                kind: String::new(),
                text: "first".to_string(),
                head: true,
            },
            PeekLine {
                at: "19:40:01".to_string(),
                kind: String::new(),
                text: "a second message long enough to wrap onto more rows ".repeat(4),
                head: true,
            },
        ];
        let state = crate::peek::PeekState {
            open: true,
            following,
            doc: Some(PeekDoc {
                state: "ready".to_string(),
                lines,
                truncated: true,
            }),
            ..crate::peek::PeekState::default()
        };
        // The draw path lays the rows out at the box inner width, so
        // the probe reads the same rows the screen shows.
        let width = 120usize.saturating_sub(crate::home::PEEK_BOX_CHROME);
        let (peek, head) = crate::peek::full_rows_and_head(&state, None, width, false);
        (peek, head)
    }

    /// Wrapped peek rows fit the box: laid out at the inner width,
    /// no body row loses its tail to the box cut marker. A full-width
    /// layout would cut four columns off every wrapped row and mark
    /// it.
    #[test]
    fn home_peek_wraps_at_the_box_inner_width() {
        let doc = fixture_doc();
        let (peek, head) = wrapping_peek(true);
        for ascii in [false, true] {
            let (edge, mark) = if ascii {
                ('|', '~')
            } else {
                ('\u{2502}', '\u{2026}')
            };
            let home_state = HomeState {
                focus: Pane::Peek,
                ..HomeState::default()
            };
            let frame = home_frame_with_scroll(
                &home_state,
                Some(&doc),
                None,
                3,
                crate::render::Outage::Live { read_s: None },
                120,
                40,
                ascii,
                &peek,
                head,
                crate::popup::TAIL_SCROLL,
                true,
                "",
                true,
            );
            let rows = table_rows(&frame, TableTag::Peek);
            // The frame boxes every row with its edges: judge the
            // content inside them.
            let inner: Vec<&str> = rows
                .iter()
                .map(|row| {
                    row.strip_prefix(edge)
                        .and_then(|row| row.strip_prefix(' '))
                        .and_then(|row| row.strip_suffix(edge))
                        .and_then(|row| row.strip_suffix(' '))
                        .unwrap_or_else(|| panic!("ascii={ascii}: a boxed row, got {row:?}"))
                })
                .collect();
            assert!(
                inner
                    .iter()
                    .any(|row| !row.contains("19:40") && row.contains("more rows")),
                "ascii={ascii}: a message wraps into continuation rows, got {inner:?}"
            );
            assert!(
                !inner.iter().any(|row| row.ends_with(mark)),
                "ascii={ascii}: no wrapped row loses its tail to the box, got {inner:?}"
            );
        }
    }

    /// The following one-row Home peek shows the newest entry's head
    /// with its time and kind, never a bare continuation line:
    /// focused with a short pane, and unfocused with the lists
    /// leaving one row. The title keeps following with nothing
    /// below. A paused one-row pane instead holds its row (the
    /// test below).
    #[test]
    fn home_peek_pins_the_newest_head_with_one_body_row() {
        let doc = fixture_doc();
        let (peek, head) = wrapping_peek(true);
        assert!(head.is_some(), "the probe document wraps its newest entry");
        for (focus, height) in [(Pane::Peek, 16u16), (Pane::Agents, 30u16)] {
            let home_state = HomeState {
                focus,
                ..HomeState::default()
            };
            let frame = home_frame_with_scroll(
                &home_state,
                Some(&doc),
                None,
                3,
                crate::render::Outage::Live { read_s: None },
                120,
                height,
                false,
                &peek,
                head,
                crate::popup::TAIL_SCROLL,
                true,
                "",
                true,
            );
            assert_eq!(
                frame.peek_visible, 1,
                "focus={focus:?} height={height}: one body row is left"
            );
            let rows = table_rows(&frame, TableTag::Peek);
            assert_eq!(
                rows.len(),
                1,
                "focus={focus:?} height={height}: the pane shows one row, got {rows:?}"
            );
            assert!(
                rows[0].contains("19:40:01") && rows[0].contains("says"),
                "focus={focus:?} height={height}: the row is the newest head, got {:?}",
                rows[0]
            );
            assert!(
                frame.peek_title.contains("(following)"),
                "focus={focus:?} height={height}: the tail reads following, got {:?}",
                frame.peek_title
            );
        }
    }

    /// Ticket 1969: an unfocused paused Home peek collapsed to one
    /// row shows the held row with its above/below counts, never the
    /// newest entry. Focusing the pane brings more rows, not a
    /// different entry: the held row is already on screen.
    #[test]
    fn home_peek_paused_one_row_holds_its_place() {
        let doc = fixture_doc();
        let (peek, head) = wrapping_peek(false);
        let body_len = peek.len() - 1;
        // Paused one row above the tail: the reviewer's collapsed
        // pane showed the newest entry with `N more above` here.
        let scroll = body_len - 2;
        let home_state = HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        };
        let frame = home_frame_with_scroll(
            &home_state,
            Some(&doc),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            30,
            false,
            &peek,
            head,
            scroll,
            false,
            "",
            true,
        );
        assert_eq!(
            frame.peek_visible, 1,
            "one body row is left, got {}",
            frame.peek_visible
        );
        let rows = table_rows(&frame, TableTag::Peek);
        assert_eq!(rows.len(), 1, "the pane shows one row, got {rows:?}");
        assert!(
            !rows[0].contains("19:40"),
            "the row is the held continuation, not a head, got {:?}",
            rows[0]
        );
        assert!(
            frame.peek_title.contains("(paused"),
            "the pane reads paused, got {:?}",
            frame.peek_title
        );
        let borders: Vec<&str> = frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == TableTag::Peek)
            .map(|half| half.text.as_str())
            .collect();
        assert!(
            borders.iter().any(|text| text.contains("1 below")),
            "the held window counts the row below, got {borders:?}"
        );
    }

    /// Ticket 1969: the real collapsed form has no body budget at
    /// all (no underline), and the starved row still shows the held
    /// entry, never the newest. The `visible == 1` case above keeps
    /// its underline; here the pane draws title, one row, border.
    #[test]
    fn home_peek_paused_starved_row_holds_its_place() {
        let doc = fixture_doc();
        let (peek, head) = wrapping_peek(false);
        let body_len = peek.len() - 1;
        let scroll = body_len - 2;
        let home_state = HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        };
        let frame = home_frame_with_scroll(
            &home_state,
            Some(&doc),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            26,
            false,
            &peek,
            head,
            scroll,
            false,
            "",
            true,
        );
        assert_eq!(
            frame.peek_visible, 0,
            "no body budget is left, got {}",
            frame.peek_visible
        );
        let rows = table_rows(&frame, TableTag::Peek);
        assert_eq!(
            rows.len(),
            1,
            "the starved pane shows one row, got {rows:?}"
        );
        assert!(
            !rows[0].contains("19:40"),
            "the row is the held continuation, not a head, got {:?}",
            rows[0]
        );
        assert!(
            frame.peek_title.contains("(paused"),
            "the pane reads paused, got {:?}",
            frame.peek_title
        );
        let has_underline = frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .any(|half| half.table == TableTag::Peek && half.role == LineRole::Rule);
        assert!(
            !has_underline,
            "a starved pane draws no underline, only title, row, border"
        );
        let borders: Vec<&str> = frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == TableTag::Peek)
            .map(|half| half.text.as_str())
            .collect();
        assert!(
            borders.iter().any(|text| text.contains("1 below")),
            "the held window counts the row below, got {borders:?}"
        );
    }

    /// Ticket 2053: the flat print threads the pane's follow state
    /// instead of pinning the tail, so a paused nonzero scroll with
    /// one row below holds its row in print exactly like the live
    /// pane, at every height and offset.
    #[test]
    fn home_lines_with_scroll_threads_the_follow_state() {
        let doc = fixture_doc();
        let (peek, _) = wrapping_peek(false);
        let home_state = HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        };
        let mut saw_split = false;
        for height in 24u16..=32 {
            for scroll in 0..=peek.len() + 1 {
                for following in [true, false] {
                    let frame = home_frame_with_scroll(
                        &home_state,
                        Some(&doc),
                        None,
                        3,
                        crate::render::Outage::Live { read_s: None },
                        120,
                        height,
                        false,
                        &peek,
                        None,
                        scroll,
                        following,
                        "",
                        true,
                    );
                    let printed = home_lines_with_scroll(
                        &home_state,
                        Some(&doc),
                        None,
                        3,
                        crate::render::Outage::Live { read_s: None },
                        120,
                        height,
                        false,
                        &peek,
                        scroll,
                        following,
                        "",
                        true,
                    );
                    assert_eq!(
                        printed,
                        frame.flatten(),
                        "height={height} scroll={scroll} following={following}: the print reads the framed window"
                    );
                }
                let following_text = home_frame_with_scroll(
                    &home_state,
                    Some(&doc),
                    None,
                    3,
                    crate::render::Outage::Live { read_s: None },
                    120,
                    height,
                    false,
                    &peek,
                    None,
                    scroll,
                    true,
                    "",
                    true,
                )
                .flatten();
                let paused_text = home_frame_with_scroll(
                    &home_state,
                    Some(&doc),
                    None,
                    3,
                    crate::render::Outage::Live { read_s: None },
                    120,
                    height,
                    false,
                    &peek,
                    None,
                    scroll,
                    false,
                    "",
                    true,
                )
                .flatten();
                saw_split |= following_text != paused_text;
            }
        }
        assert!(
            saw_split,
            "the grid covers no window where the follow state matters, so the threading pins nothing"
        );
    }

    fn state_on_agents() -> HomeState {
        HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        }
    }

    /// The body-row texts of one table: title, header, rule, detail
    /// and border lines stay out, so row counts survive chrome.
    fn table_rows(frame: &HomeFrame, table: TableTag) -> Vec<String> {
        frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == table && half.role == LineRole::Row)
            .map(|half| half.text.clone())
            .collect()
    }

    /// Whether a table text names windowed-out rows: a directional
    /// scroll count (`1 more below`, `1 above, 3 below`) or the
    /// `+N more` hidden-rows marker, which ends the line with no
    /// trailing space on a narrow title. Only digit-led markers
    /// count, so an item titled `Ask for more context` never reads
    /// as a hidden-rows marker.
    fn names_hidden(text: &str) -> bool {
        has_plus_more(text) || has_counted_side(text)
    }

    /// Whether `text` holds a `+N more` hidden-rows marker: a `+`
    /// with ASCII digits, then ` more` ending at a word boundary,
    /// so the end-of-line narrow-title marker counts while `Ask
    /// for more context` never does.
    fn has_plus_more(text: &str) -> bool {
        let bytes = text.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i] == b'+' {
                let mut j = i + 1;
                while j < bytes.len() && bytes[j].is_ascii_digit() {
                    j += 1;
                }
                if j > i + 1 && word_starts(&text[j..], " more") {
                    return true;
                }
            }
            i += 1;
        }
        false
    }

    /// Whether `text` holds a digit-led scroll count: `N more
    /// below`, `N more above`, or the `A above, B below` pair.
    /// The digits anchor the match and every keyword ends at a
    /// word boundary, so `moreover` and bare `see above` never
    /// count. Bare `N above` or `N below` alone never names a
    /// marker outside the pair, so the pair needs both sides.
    fn has_counted_side(text: &str) -> bool {
        has_digit_word(text, " more below")
            || has_digit_word(text, " more above")
            || (has_digit_word(text, " above") && has_digit_word(text, " below"))
    }

    /// Whether `text` holds an ASCII digit run followed by
    /// `word` ending at a word boundary, so `1 more below`
    /// counts while `moreover` and `see above` never do.
    fn has_digit_word(text: &str, word: &str) -> bool {
        let bytes = text.as_bytes();
        let mut i = 0;
        while i < bytes.len() {
            if bytes[i].is_ascii_digit() {
                let mut j = i;
                while j < bytes.len() && bytes[j].is_ascii_digit() {
                    j += 1;
                }
                if word_starts(&text[j..], word) {
                    return true;
                }
                i = j;
            } else {
                i += 1;
            }
        }
        false
    }

    /// Whether `rest` starts with `word` followed by a word
    /// boundary (end of text or a non-alphanumeric), so ` more`
    /// rejects `moreover` and ` below` rejects `belowx`.
    fn word_starts(rest: &str, word: &str) -> bool {
        rest.strip_prefix(word).is_some_and(|tail| {
            tail.chars()
                .next()
                .is_none_or(|c| !c.is_ascii_alphanumeric())
        })
    }

    /// The non-blank body-row texts of one table: the pair pads
    /// its shorter side with blank halves, which carry no row.
    fn table_content_rows(frame: &HomeFrame, table: TableTag) -> Vec<String> {
        table_rows(frame, table)
            .into_iter()
            .filter(|text| !text.trim().is_empty())
            .collect()
    }

    /// The underline text of one table (heavy when focused).
    fn table_rule(frame: &HomeFrame, table: TableTag) -> String {
        frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == table && half.role == LineRole::Rule)
            .map(|half| half.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }

    /// The selected (reverse-bar) body-row texts of one table.
    fn table_selected(frame: &HomeFrame, table: TableTag) -> Vec<String> {
        frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == table && half.role == LineRole::Row && half.selected)
            .map(|half| half.text.clone())
            .collect()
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
    fn the_down_title_keeps_the_host_and_names_the_last_good_age() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(Some(&doc), 40, crate::render::Outage::Down { cold: None }),
            "host-1  Cannot reach the server; showing data from 40s."
        );
    }

    #[test]
    fn the_live_title_keeps_the_as_of_freshness() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(Some(&doc), 3, crate::render::Outage::Live { read_s: None }),
            "host-1  data as of 19:42:16, 3 s ago"
        );
    }

    #[test]
    fn the_slow_title_names_the_elapsed_read_beside_the_age() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(
                Some(&doc),
                40,
                crate::render::Outage::Slow {
                    elapsed_s: 6,
                    cold: None
                }
            ),
            "host-1  Server slow (6 s); showing data from 40s."
        );
    }

    #[test]
    fn the_read_title_names_a_slow_read() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(
                Some(&doc),
                3,
                crate::render::Outage::Live { read_s: Some(3) }
            ),
            "host-1  data as of 19:42:16, 3 s ago (read 3 s)"
        );
    }

    #[test]
    fn the_cold_title_names_the_address_and_the_retry() {
        // Down from the very first poll: with no snapshot the
        // header names the tried address and the poll interval
        // instead of the bare no-snapshot wording, through the
        // shared sanitiser. Waiting (no failure yet) keeps the
        // bare wording.
        assert_eq!(
            title_line(
                None,
                0,
                crate::render::Outage::Down {
                    cold: Some(("127.0.0.1:8420", 2))
                }
            ),
            "Cannot reach the server at 127.0.0.1:8420; retrying in 2 s."
        );
        assert_eq!(
            title_line(
                None,
                0,
                crate::render::Outage::Down {
                    cold: Some(("127.0.0.1:84\x1b[2J20", 5))
                }
            ),
            "Cannot reach the server at 127.0.0.1:8420; retrying in 5 s.",
            "the address rides through render::clean"
        );
        assert_eq!(
            title_line(None, 0, crate::render::Outage::Live { read_s: None }),
            words::NO_SNAPSHOT_YET,
            "waiting keeps the bare wording"
        );
    }

    #[test]
    fn the_down_header_marks_the_title_and_keeps_every_pane() {
        // The outage reads once in the title, in the error tone,
        // beside the unchanged verdict and panes: the last good
        // data stays visible, marked as last read.
        let doc = fixture_doc();
        let state = HomeState {
            focus: Pane::NeedsYou,
            fold_ended: false,
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            40,
            crate::render::Outage::Down { cold: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.header[0].text,
            "host-1  Cannot reach the server; showing data from 40s."
        );
        assert_eq!(frame.header[0].tone, Tone::Err);
        assert_eq!(
            frame
                .header
                .iter()
                .filter(|line| line.text.contains(words::CANNOT_REACH))
                .count(),
            1,
            "the outage reads once, got {:?}",
            frame.header
        );
        assert!(
            frame.header.iter().any(|line| line
                .text
                .contains("7 things need you (2 running, 1 waiting, 1 held).")),
            "the verdict stays, got {:?}",
            frame.header
        );
        assert!(
            !frame.needs_block().is_empty() && !frame.agents_block().is_empty(),
            "the panes keep their rows, got {frame:?}"
        );
        let live = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(live.header[0].tone, Tone::Dim);
        assert!(
            !live.header[0].text.contains(words::CANNOT_REACH),
            "a live read names no outage, got {:?}",
            live.header
        );
    }

    #[test]
    fn the_cold_empty_screen_names_the_outage_and_the_hint_only() {
        // Down from the very first poll: the header names the
        // tried address and the retry, the body says what to do in
        // one line, and the list-fallback lines are gone (they name
        // a different, wrong failure for this state). The title
        // reads in the error tone; the selection stays empty.
        let mut state = HomeState::default();
        let mut selected: Option<String> = Some("agent-b2".to_string());
        ensure_selection(&mut state, &mut selected, None);
        assert_eq!(selected, None, "no snapshot selects nothing");
        let frame = home_frame(
            &state,
            None,
            None,
            0,
            crate::render::Outage::Down {
                cold: Some(("127.0.0.1:8420", 2)),
            },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.header[0].text,
            "Cannot reach the server at 127.0.0.1:8420; retrying in 2 s."
        );
        assert_eq!(frame.header[0].tone, Tone::Err);
        assert_eq!(
            frame
                .header
                .iter()
                .filter(|line| line.text.contains(words::CANNOT_REACH_AT))
                .count(),
            1,
            "the outage reads once, got {:?}",
            frame.header
        );
        assert!(
            frame.header_text().contains(words::TUNNEL_HINT),
            "the body says what to do, got {:?}",
            frame.header
        );
        let body = frame.header_text()
            + &frame.needs_block().join("\n")
            + &frame.agents_block().join("\n");
        assert!(
            !body.contains(words::LIST_FAILED),
            "no list-failed line, got {body:?}"
        );
        assert!(
            !body.contains(words::AGENTS_FAILED),
            "no agent-list-failed line, got {body:?}"
        );
        assert!(
            !body.contains(words::NO_SNAPSHOT_YET),
            "no bare no-snapshot line beside the sentence, got {body:?}"
        );
        let live = home_frame(
            &HomeState::default(),
            None,
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert!(
            !live.header[0].text.contains(words::CANNOT_REACH_AT),
            "waiting names no outage, got {:?}",
            live.header
        );
    }

    #[test]
    fn the_help_overlay_names_the_detected_colour() {
        // The `?` overlay ends with the detected colour line, so the
        // operator sees what the startup picked.
        let doc = fixture_doc();
        let state = HomeState {
            show_help: true,
            help_color: "colour: 16 (COLORTERM unset), theme dark".to_string(),
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let header = frame.header_text();
        assert!(
            header.contains("every version 1 key"),
            "help still shows its keys, got {header:?}"
        );
        assert_eq!(
            frame.header.last().map(|line| line.text.as_str()),
            Some("colour: 16 (COLORTERM unset), theme dark"),
            "the colour line closes the overlay, got {header:?}"
        );
        assert_eq!(
            frame.header.last().map(|line| line.tone),
            Some(Tone::Dim),
            "the colour line reads dim"
        );
        // Without a detection there is no colour line: the overlay
        // is the help text plus the hint bar only.
        let state = HomeState {
            show_help: true,
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert!(
            !frame.header_text().contains("colour:"),
            "no detection names no colour, got {:?}",
            frame.header_text()
        );
    }

    #[test]
    fn the_help_overlay_names_the_outage_once() {
        // The help overlay rides under the title, so it inherits
        // the down sentence; nothing appends it again.
        let doc = fixture_doc();
        let state = HomeState {
            show_help: true,
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            40,
            crate::render::Outage::Down { cold: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let header = frame.header_text();
        assert_eq!(
            header.matches(words::CANNOT_REACH).count(),
            1,
            "help names the outage once, got {header:?}"
        );
        assert!(
            header.contains("every version 1 key"),
            "help still shows its keys, got {header:?}"
        );
    }

    #[test]
    fn the_cold_help_overlay_names_the_outage_once() {
        // With no snapshot the help overlay rides under the cold
        // title, so it inherits the down sentence; nothing appends
        // it again, and the list fallbacks stay out.
        let state = HomeState {
            show_help: true,
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            None,
            None,
            0,
            crate::render::Outage::Down {
                cold: Some(("127.0.0.1:8420", 2)),
            },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let header = frame.header_text();
        assert_eq!(
            header.matches(words::CANNOT_REACH_AT).count(),
            1,
            "cold help names the outage once, got {header:?}"
        );
        assert!(
            header.contains("127.0.0.1:8420"),
            "cold help keeps the address, got {header:?}"
        );
        assert!(
            header.contains("every version 1 key"),
            "cold help still shows its keys, got {header:?}"
        );
        assert!(
            !header.contains(words::LIST_FAILED),
            "cold help names no list fallback, got {header:?}"
        );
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
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-b2"));
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveUp,
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveUp,
            &[],
            true,
        );
        assert_eq!(
            selected.as_deref(),
            Some("agent-a9"),
            "motions clamp at the first row"
        );
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::LastRow,
            &[],
            true,
        );
        assert_eq!(
            selected.as_deref(),
            Some("agent-a8"),
            "ended rows stay folded"
        );
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FirstRow,
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-a9"));
    }

    #[test]
    fn counts_and_half_screens_move_by_rows() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = Some("agent-a9".to_string());
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveCount(2),
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-a1"));
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveCount(-2),
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        state.view_height = 4;
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::HalfDown,
            &[],
            true,
        );
        assert_eq!(
            selected.as_deref(),
            Some("agent-a1"),
            "half of 4 rows is two"
        );
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::HalfUp,
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-a9"));
    }

    #[test]
    fn motions_follow_the_focused_pane() {
        let doc = fixture_doc();
        let mut state = HomeState::default();
        assert_eq!(state.focus, Pane::NeedsYou);
        let mut selected = Some("agent-a9".to_string());
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
        assert_eq!(state.need_cursor, 1, "needs-you moves on its pane");
        assert_eq!(selected.as_deref(), Some("agent-a9"), "agents stay put");
        state.focus = Pane::Peek;
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
        assert_eq!(state.need_cursor, 1, "peek scrolling belongs to T3");
    }

    #[test]
    fn tab_cycles_focus_and_jumps_land() {
        // Tab walks the drawn panes: with the peek pane closed it
        // cycles Needs you, Running now, Limits; open, the peek
        // pane joins after Limits. Tab never parks focus where no
        // rule or cursor can show.
        let doc = fixture_doc();
        // Focus probes size emptiness only: plain rows stand in for
        // laid-out pane rows, which the frame tests pin.
        let peek_open = vec![
            vec![CellSeg::plain(
                "Peek: repo-b#7 worker running (following)".to_string(),
                Tone::Text,
            )],
            vec![CellSeg::plain(
                "19:40:00 curve summary written".to_string(),
                Tone::Text,
            )],
        ];
        let closed: &[Vec<CellSeg>] = &[];
        let mut state = HomeState::default();
        let mut selected = None;
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Agents);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Limits);
        // The Limits overlay toggles from Tab at this width: the
        // first Tab opens the overlay in place, the next moves on
        // with it closed.
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Limits);
        assert!(state.limits_overlay, "Tab on Limits opens the overlay");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        assert!(!state.limits_overlay, "moving on closes the overlay");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Limits);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Agents, "`h` steps focus back");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpNeeds,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpAgents,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Agents);
        // A closed pane hides from the focus order: `gp` stays
        // quiet and Tab skips it.
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpPeek,
            closed,
            true,
        );
        assert_eq!(
            state.focus,
            Pane::Agents,
            "`gp` moves no focus while closed"
        );
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::Limits);
        // Open, Tab cycles through the peek pane and `gp` lands it.
        // The probe reads the mirrored size, so size it roomy enough
        // that the short peek and Limits both draw: at tight sizes a
        // long peek collapses Limits and Tab skips it instead (pinned
        // below).
        state.view_width = 120;
        state.view_height = 40;
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpPeek,
            &peek_open,
            true,
        );
        assert_eq!(state.focus, Pane::Peek, "`gp` jumps to the open pane");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek_open,
            true,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            &peek_open,
            true,
        );
        assert_eq!(state.focus, Pane::Peek);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            &peek_open,
            true,
        );
        assert_eq!(state.focus, Pane::Limits);
        // Even from an undrawn pane Tab recovers to a drawn one.
        state.focus = Pane::Peek;
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
            true,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
    }

    #[test]
    fn tab_always_leaves_exactly_one_focus_rule_on_screen() {
        // The N2 rule: after any Tab, Shift-Tab, `p`, `gp` or Esc
        // exactly one pane carries the heavy rule, at every size.
        // Limits and the peek pane join the cycle only where they can
        // show their title, their rule and a row, so the focused pane
        // always marks one rule. The probe reads the mirrored
        // terminal size, so each size Tabs at its own size; the frame
        // reads the same peek lines the probe sized.
        let doc = fixture_doc();
        let peek_open = vec![
            vec![CellSeg::plain(
                "Peek: repo-b#7 worker running (following)".to_string(),
                Tone::Text,
            )],
            vec![CellSeg::plain(
                "19:40:00 curve summary written".to_string(),
                Tone::Text,
            )],
        ];
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20), (40, 12)] {
            for open in [false, true] {
                let mut state = HomeState::default();
                state.view_width = width as usize;
                state.view_height = height as usize;
                let mut selected = Some("agent-b2".to_string());
                let peek: &[Vec<CellSeg>] = if open { &peek_open } else { &[] };
                for action in [
                    Action::FocusNext,
                    Action::JumpPeek,
                    Action::FocusNext,
                    Action::FocusPrev,
                    Action::FocusPrev,
                    Action::JumpPeek,
                    Action::FocusNext,
                ] {
                    on_action(&mut state, &mut selected, Some(&doc), action, peek, true);
                    let frame = home_frame(
                        &state,
                        Some(&doc),
                        selected.as_deref(),
                        3,
                        crate::render::Outage::Live { read_s: None },
                        width,
                        height,
                        false,
                        peek,
                        "",
                        true,
                    );
                    let rules = usize::from(frame.needs_heavy)
                        + usize::from(frame.agents_heavy)
                        + usize::from(frame.limits_heavy)
                        + usize::from(frame.peek_heavy);
                    assert_eq!(
                        rules, 1,
                        "{width}x{height} after {action:?} (open={open}): one rule, got {frame:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn an_overflowing_pair_names_its_hidden_rows_and_keeps_one_rule() {
        // Thirty extra agent rows at 100x10 leave the body five
        // rows: Needs you keeps its chrome, its fixed detail and a
        // scroll count, while the pair hides and Tab still parks
        // exactly one heavy rule. The shown table names its hidden
        // rows instead of dropping them silently.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        for n in 0..30 {
            value["agents"]
                .as_array_mut()
                .expect("agents read as an array")
                .push(
                    serde_json::json!({"id": format!("agent-overflow-{n}"), "status": "running"}),
                );
        }
        let doc: Snapshot = serde_json::from_value(value).expect("overflow parses");
        let mut state = HomeState::default();
        // The app mirrors the terminal size into the state on
        // Resize; the Tab probe reads the same mirror.
        state.view_width = 100;
        state.view_height = 10;
        let frame = home_frame(
            &state,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            100,
            10,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.flatten().len(),
            10,
            "no blank row and no overflow, got {:?}",
            frame.flatten()
        );
        let needs = frame.needs_block().join("\n");
        assert!(
            needs.contains(&words::more_hidden(7)),
            "Needs you names its hidden rows, got {needs:?}"
        );
        assert!(
            frame.agents_title.is_empty() && frame.limits_title.is_empty(),
            "the starved pair hides, got {:?} {:?}",
            frame.agents_title,
            frame.limits_title
        );
        for pane in [Pane::NeedsYou, Pane::Agents, Pane::Limits] {
            state.focus = pane;
            let frame = home_frame(
                &state,
                Some(&doc),
                selected_none(),
                0,
                crate::render::Outage::Live { read_s: None },
                100,
                10,
                false,
                &[],
                "",
                true,
            );
            let rules = usize::from(frame.needs_heavy)
                + usize::from(frame.agents_heavy)
                + usize::from(frame.limits_heavy);
            assert_eq!(rules, 1, "{pane:?} still marks one rule");
        }
    }

    /// Fixture snapshot with extra needs-you items and agent rows:
    /// the ledger sweep scrolls every offset through its window.
    fn long_doc(extra_needs: usize, extra_agents: usize) -> Snapshot {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        for n in 0..extra_needs {
            value["needs_you"]["items"]
                .as_array_mut()
                .expect("needs read as an array")
                .push(serde_json::json!({
                    "kind": "stuck",
                    "ref": format!("repo-a#{}", 900 + n),
                    "title": format!("Sweep item {n} holds the line"),
                    "since": 900.0 - (n as f64),
                    "why": "The sweep needs one more row.",
                    "do": "Keep scrolling.",
                }));
        }
        for n in 0..extra_agents {
            value["agents"]
                .as_array_mut()
                .expect("agents read as an array")
                .push(serde_json::json!({
                    "id": format!("agent-sweep-{n}"),
                    "status": "running",
                    "repo": "repo-a",
                    "number": 900 + n,
                    "role": "worker",
                }));
        }
        serde_json::from_value(value).expect("sweep doc parses")
    }

    /// Parse a bottom-border label into its hidden counts: `4 above,
    /// 19 below` names both sides, `3 more below` one side, and an
    /// empty label neither. A T2 list footer names every hidden row
    /// in one `+N more` marker instead, which reads as the below
    /// count here (a joined fold label rides along without an above
    /// or below word, so it contributes no count).
    fn parse_counts(label: &str) -> (usize, usize) {
        fn before(word: &str, label: &str) -> usize {
            let words: Vec<&str> = label.split_whitespace().collect();
            for (index, token) in words.iter().enumerate() {
                if token.trim_end_matches(',') == word {
                    for prior in words[..index].iter().rev() {
                        if let Ok(count) = prior.trim_end_matches(',').parse::<usize>() {
                            return count;
                        }
                    }
                }
            }
            0
        }
        let (above, below) = (before("above", label), before("below", label));
        if above == 0 && below == 0 {
            (0, before("more", label))
        } else {
            (above, below)
        }
    }

    /// The character at one display column, or `None` past the
    /// line: combining marks ride with their base, so the walk
    /// measures whole characters, never code points.
    fn char_at_display(text: &str, column: usize) -> Option<char> {
        let mut taken = 0usize;
        for ch in text.chars() {
            if taken == column {
                return Some(ch);
            }
            taken += unicode_width::UnicodeWidthChar::width(ch).unwrap_or(0);
        }
        None
    }

    /// The Needs-you sentence row for a sweep doc: the empty-fleet
    /// sentence or the failure line, mirroring `needs_content` so the
    /// span assertion reads what the table draws. `None` for docs
    /// with listed items, which draw column rows instead.
    fn needs_sentence(doc: &Snapshot) -> Option<String> {
        if doc.section_is_error("needs_you") {
            let detail = match &doc.needs_you {
                Some(crate::model::Section::Error { error }) => error.as_deref(),
                _ => None,
            };
            return Some(words::data_problem_card_line("needs_you", detail));
        }
        if doc.needs_you.is_none() {
            return Some(words::LIST_FAILED.to_string());
        }
        if needs_items(doc).is_empty() {
            let mut line = words::NOTHING_NEEDS_YOU.to_string();
            let rest = needs_verdict_rest(doc);
            if !rest.is_empty() {
                line.push(' ');
                line.push_str(&rest);
            }
            return Some(line);
        }
        None
    }

    /// The display-column positions of the interior vertical rules on
    /// one joined line: header `│` separators or underline `┴`/`┷`
    /// closers and `┼` seams. Edges never count: only the columns
    /// where the header and its underline must agree.
    fn rule_columns(text: &str) -> Vec<usize> {
        let chars: Vec<char> = text.chars().collect();
        let mut columns = Vec::new();
        let mut column = 0usize;
        for (index, mark) in chars.iter().enumerate() {
            let width = unicode_width::UnicodeWidthChar::width(*mark).unwrap_or(0);
            let edge = index == 0 || index + 1 == chars.len();
            if !edge && matches!(mark, '│' | '┴' | '┷' | '┼') {
                columns.push(column);
            }
            column += width;
        }
        columns
    }

    /// One ledger frame invariant per blocker, over every sweep doc:
    /// every table line is exactly the frame width, pair halves share
    /// one junction column, the header and its underline agree on
    /// every column rule, every line wears its role's edges, exactly
    /// one pane carries the heavy rule, no attached top hangs under a
    /// bottom corner, and above plus drawn plus below equals every
    /// scrolling total, including peek.
    #[allow(clippy::too_many_arguments)]
    fn assert_ledger_frame(
        frame: &HomeFrame,
        doc: &Snapshot,
        fold_ended: bool,
        ascii: bool,
        wide: bool,
        peek_total: usize,
        peek_scroll: usize,
        width: usize,
        tag: &str,
        roomy: bool,
        floor: usize,
    ) {
        use crate::table::display_width;
        let rules = usize::from(frame.needs_heavy)
            + usize::from(frame.agents_heavy)
            + usize::from(frame.limits_heavy)
            + usize::from(frame.peek_heavy);
        assert_eq!(rules, 1, "{tag}: one heavy rule, got {frame:?}");
        // Every line fills the frame; halves share one junction; the
        // join is what draw draws.
        for line in &frame.body {
            let text = line.text();
            assert_eq!(
                display_width(text.as_str()),
                width,
                "{tag}: a table line fills the frame, got {text:?}"
            );
            match line.halves.as_slice() {
                [half] => {
                    let first = half.text.chars().next().unwrap_or(' ');
                    let last = half.text.chars().next_back().unwrap_or(' ');
                    assert!(
                        matches!(first, '┌' | '┏' | '├' | '┝' | '└' | '┗' | '│'),
                        "{tag}: the box opens on an edge, got {:?}",
                        half.text
                    );
                    assert!(
                        matches!(last, '┐' | '┓' | '┤' | '┥' | '┘' | '┛' | '│'),
                        "{tag}: the box closes on an edge, got {:?}",
                        half.text
                    );
                }
                [left, right] => {
                    // The shared junction belongs to both halves: the
                    // join is the line, with no gap and no lost border.
                    assert_eq!(
                        left.text.chars().next_back(),
                        right.text.chars().next(),
                        "{tag}: halves share one junction, got {left:?} {right:?}",
                        left = left.text,
                        right = right.text,
                    );
                    assert_eq!(
                        display_width(left.text.as_str()) + display_width(right.text.as_str()) - 1,
                        width,
                        "{tag}: a joined line fills the frame, got {left:?} {right:?}",
                        left = left.text,
                        right = right.text,
                    );
                    assert_eq!(
                        crate::table::pair_row(&left.text, &right.text),
                        text,
                        "{tag}: flatten joins what draw draws"
                    );
                }
                _ => panic!("{tag}: a body line has one half or two"),
            }
            // Role edges on the joined line: titles open the corners,
            // headers and rows ride the verticals, rules close the
            // columns, borders close the box.
            let roles: Vec<LineRole> = line.halves.iter().map(|half| half.role).collect();
            let same = roles.windows(2).all(|pair| pair[0] == pair[1]);
            let spill = roles == vec![LineRole::Row, LineRole::Detail]
                || roles == vec![LineRole::Detail, LineRole::Row];
            assert!(
                same || spill,
                "{tag}: one line, one role except the detail spill, got {roles:?} in {text:?}"
            );
            let role = roles[0];
            let first = text.chars().next().unwrap_or(' ');
            let last = text.chars().next_back().unwrap_or(' ');
            match role {
                LineRole::Title => assert!(
                    matches!(first, '┌' | '┏' | '├' | '┝') && matches!(last, '┐' | '┓' | '┤' | '┥'),
                    "{tag}: a title opens the corners, got {text:?}"
                ),
                LineRole::Header | LineRole::Row | LineRole::Detail => assert!(
                    first == '│' && last == '│',
                    "{tag}: content rides the verticals, got {text:?}"
                ),
                LineRole::Rule => assert!(
                    matches!(first, '├' | '┝') && matches!(last, '┤' | '┥'),
                    "{tag}: a rule closes the columns, got {text:?}"
                ),
                LineRole::Border => assert!(
                    matches!(first, '└' | '┗') && matches!(last, '┘' | '┛'),
                    "{tag}: a border closes the box, got {text:?}"
                ),
            }
        }
        // No attached top under a bottom corner: a shared row opens
        // under content, and a labeled border keeps its own box with
        // a detached open below it.
        let joined: Vec<String> = frame.body.iter().map(|line| line.text()).collect();
        if let Some(first) = joined.first() {
            assert!(
                !first.starts_with('├'),
                "{tag}: the first table opens detached, got {first:?}"
            );
        }
        for pair in joined.windows(2) {
            let (upper, lower) = (&pair[0], &pair[1]);
            assert!(
                !(upper.starts_with('└') && lower.starts_with('├')),
                "{tag}: no attached top hangs under a corner, got {upper:?} over {lower:?}"
            );
        }
        // The header and its underline agree on every column rule, per
        // table: a drifted `┼` or a missing `┴` fails here, not on the
        // screen.
        let mut headers: std::collections::HashMap<TableTag, String> =
            std::collections::HashMap::new();
        let mut underlines: std::collections::HashMap<TableTag, String> =
            std::collections::HashMap::new();
        for line in &frame.body {
            if line.halves.len() != 1 {
                continue;
            }
            let half = &line.halves[0];
            match half.role {
                LineRole::Header => {
                    headers.insert(half.table, line.text());
                }
                LineRole::Rule => {
                    underlines.insert(half.table, line.text());
                }
                _ => {}
            }
        }
        for (table, header) in &headers {
            // The pair header joins two halves, so its rules read off
            // the joined line below instead of one half.
            if *table == TableTag::Agents || *table == TableTag::Limits {
                continue;
            }
            if let Some(rule) = underlines.get(table) {
                assert_eq!(
                    rule_columns(header),
                    rule_columns(rule),
                    "{tag}: {table:?} rules sit under their header columns"
                );
            }
        }
        // The joined pair header against the joined pair rule.
        let pair_header = frame.body.iter().find(|line| {
            line.halves.len() == 2 && line.halves.iter().all(|half| half.role == LineRole::Header)
        });
        let pair_rule = frame.body.iter().find(|line| {
            line.halves.len() == 2 && line.halves.iter().all(|half| half.role == LineRole::Rule)
        });
        if let (Some(header), Some(rule)) = (pair_header, pair_rule) {
            assert_eq!(
                rule_columns(&header.text()),
                rule_columns(&rule.text()),
                "{tag}: the pair rules sit under their header columns"
            );
        }
        // The joining row under a shared pair bottom carries the
        // shared junction: when the pair omits its bottom border
        // (nothing folded, nothing hidden) and the peek pane opens
        // attached on that row, the split column reads `┴` (`+` in
        // ASCII), closing the pair above instead of hanging a bare
        // rule under it. Stacked and narrow frames join no pair, so
        // they never reach the assertion.
        let pair_split = frame
            .body
            .iter()
            .find_map(|line| (line.halves.len() == 2).then_some(line.left_width));
        let pair_border_drawn = frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .any(|half| {
                matches!(half.table, TableTag::Agents | TableTag::Limits)
                    && half.role == LineRole::Border
            });
        if let Some(left_outer) = pair_split {
            if !pair_border_drawn {
                let joining = frame
                    .body
                    .iter()
                    .flat_map(|line| line.halves.iter())
                    .find(|half| half.table == TableTag::Peek && half.role == LineRole::Title)
                    .expect("an attached peek opens its top on the shared row");
                let column = left_outer.saturating_sub(1);
                assert_eq!(
                    char_at_display(&joining.text, column),
                    Some(if ascii { '+' } else { '┴' }),
                    "{tag}: the joining row carries the shared junction, got {:?}",
                    joining.text
                );
            }
        }
        // Needs you: above plus drawn plus below equals the rows. A
        // sentence row (the empty calm line, the failure line) counts
        // as the one row when there are no items.
        if !frame.needs_title.is_empty() {
            let total = match &doc.needs_you {
                Some(Section::Data(needs)) if !needs.items.is_empty() => needs.items.len(),
                _ => 1,
            };
            let drawn = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .filter(|half| half.table == TableTag::Needs && half.role == LineRole::Row)
                .count();
            match frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .find(|half| half.table == TableTag::Needs && half.role == LineRole::Border)
            {
                Some(border) => {
                    let (above, below) = parse_counts(&border.text);
                    assert_eq!(
                        above + drawn + below,
                        total,
                        "{tag}: Needs you counts stay exact, got {above} above, {drawn} drawn, \
                         {below} below of {total} in {:?}",
                        border.text
                    );
                }
                None => assert_eq!(
                    drawn, total,
                    "{tag}: a shared bottom border hides no Needs you row"
                ),
            }
            // With room for every floor, the list keeps its body
            // floor of rows: four at the wide width, three below.
            if roomy {
                assert!(
                    drawn >= total.min(floor),
                    "{tag}: Needs you keeps its floor, got {drawn} drawn of {total}"
                );
            }
            // The empty and errored sentences span the whole pane:
            // the whole sentence shows on one Needs-you line at
            // every width 80 and up, never squeezed into one column
            // cell. Past the pane edge the cut lands at the pane
            // edge with the shared marker, never at a column rule. A
            // starved table draws its chrome only: then the border
            // names the one hidden sentence instead.
            if width >= 80 {
                if let Some(sentence) = needs_sentence(doc) {
                    let row = frame
                        .body
                        .iter()
                        .flat_map(|line| line.halves.iter())
                        .find(|half| half.table == TableTag::Needs && half.role == LineRole::Row);
                    match row {
                        None => assert_eq!(
                            drawn, 0,
                            "{tag}: a starved sentence hides named, got {drawn} drawn"
                        ),
                        Some(row) => {
                            let inner = row.text.trim_matches(['│', '|']).to_string();
                            assert!(
                                !inner.contains('│') && !inner.contains('|'),
                                "{tag}: the sentence spans the pane, got {:?}",
                                row.text
                            );
                            let mark = crate::render::truncation_mark(ascii);
                            if display_width(sentence.as_str()) <= display_width(inner.as_str()) {
                                assert!(
                                    inner.contains(&sentence),
                                    "{tag}: the whole sentence shows, got {inner:?}"
                                );
                            } else {
                                assert!(
                                    inner.trim_end().ends_with(mark),
                                    "{tag}: the cut lands at the pane edge, got {inner:?}"
                                );
                            }
                        }
                    }
                }
            }
        }
        // Running now: padding halves carry no row, content does. An
        // empty fleet spans its next-start sentences instead of
        // column rows; an unreadable section spans its failure line.
        if !frame.agents_title.is_empty() {
            let total = match &doc.agents {
                Some(Section::Data(_)) if !agent_rows(doc, fold_ended).is_empty() => {
                    agent_rows(doc, fold_ended).len()
                }
                Some(Section::Data(rows)) if rows.is_empty() => 1 + next_starts_entries(doc).len(),
                _ => 1,
            };
            // The footer marker counts the folded-ended rows too, so
            // the conserved total spans every row, folded or shown.
            let folded = if fold_ended { ended_count(doc) } else { 0 };
            let drawn = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .filter(|half| {
                    half.table == TableTag::Agents
                        && half.role == LineRole::Row
                        && half.text.chars().any(|c| c.is_alphanumeric())
                })
                .count();
            match frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .find(|half| half.table == TableTag::Agents && half.role == LineRole::Border)
            {
                Some(border) => {
                    let (above, below) = parse_counts(&border.text);
                    assert_eq!(
                        above + drawn + below,
                        total + folded,
                        "{tag}: Running now counts stay exact, got {above} above, {drawn} drawn, \
                         {below} below of {total} with {folded} folded in {:?}",
                        border.text
                    );
                }
                None => assert_eq!(
                    drawn, total,
                    "{tag}: a shared bottom border hides no Running now row"
                ),
            }
            if roomy {
                assert!(
                    drawn >= total.min(floor),
                    "{tag}: Running now keeps its floor, got {drawn} drawn of {total}"
                );
            }
        }
        // Limits: the meter and sentence rows fit one to one.
        if !frame.limits_title.is_empty() {
            let total = crate::limits::table_rows(doc, ascii, wide).len();
            let drawn = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .filter(|half| {
                    half.table == TableTag::Limits
                        && half.role == LineRole::Row
                        && half.text.chars().any(|c| c.is_alphanumeric())
                })
                .count();
            match frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .find(|half| half.table == TableTag::Limits && half.role == LineRole::Border)
            {
                Some(border) => {
                    let (above, below) = parse_counts(&border.text);
                    assert_eq!(
                        above + drawn + below,
                        total,
                        "{tag}: Limits counts stay exact, got {above} above, {drawn} drawn, \
                         {below} below of {total} in {:?}",
                        border.text
                    );
                }
                None => assert_eq!(
                    drawn, total,
                    "{tag}: a shared bottom border hides no Limits row"
                ),
            }
            if roomy {
                assert!(
                    drawn >= total.min(floor),
                    "{tag}: Limits keeps its floor, got {drawn} drawn of {total}"
                );
            }
        }
        // Peek: the scrolled offset joins the windowed counts, so
        // above plus drawn plus below equals the whole document.
        if !frame.peek_title.is_empty() {
            let drawn = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .filter(|half| half.table == TableTag::Peek && half.role == LineRole::Row)
                .count();
            let border = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .find(|half| half.table == TableTag::Peek && half.role == LineRole::Border)
                .expect("the peek box closes");
            let (above, below) = parse_counts(&border.text);
            // The frame clamps the offset into its visible window, so
            // the named above never runs past the requested scroll;
            // at the end it is the smaller, windowed count. Ticket
            // 1790 lets the pin pass the scroll: a single hidden row
            // pins the tail (exactly one row past), and a starved
            // pane shows the newest entry instead of a marker-only
            // pane. Both land on the newest with nothing below.
            if above > peek_scroll {
                assert_eq!(
                    below, 0,
                    "{tag}: a pin shows the newest, got {above} above, {below} below in {:?}",
                    border.text
                );
                if frame.peek_visible != 0 {
                    assert_eq!(
                        above,
                        peek_scroll + 1,
                        "{tag}: a pin moves one row past the scroll, got {above} for scroll \
                         {peek_scroll} in {:?}",
                        border.text
                    );
                }
            }
            // `following` shows at the fresh top and with the
            // tail visible; a cut tail below the top on a tracking
            // pane reads scrolled with the rows hidden above
            // instead. A held pane keeps its paused word anywhere,
            // so it constrains nothing.
            if frame.peek_title.contains("(following)") {
                assert!(
                    below == 0 || above == 0,
                    "{tag}: following reads at the fresh top or with the tail visible, got \
                     {:?} with {above} above, {below} below",
                    frame.peek_title,
                );
            }
            if frame.peek_title.contains("(scrolled,") {
                assert!(
                    below > 0,
                    "{tag}: scrolled names a cut tail, got {:?} with {above} above, \
                     {below} below",
                    frame.peek_title,
                );
            }
            assert_eq!(
                above + drawn + below,
                peek_total,
                "{tag}: peek counts stay exact, got {above} above, {drawn} drawn, \
                 {below} below of {peek_total} in {:?}",
                border.text
            );
        }
    }

    /// The sweep documents: the fixture, many rows, an empty fleet,
    /// and an errored section, so the counts hold past the happy
    /// path. The empty fleet keeps the plan section, so its next
    /// starts still read; the errored sections read their failure
    /// lines.
    fn sweep_docs() -> Vec<(&'static str, Snapshot)> {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        let mut docs = vec![
            (
                "fixture",
                serde_json::from_value(value.clone()).expect("fixture parses"),
            ),
            ("many", long_doc(25, 25)),
        ];
        let mut empty = value.clone();
        empty["needs_you"]["items"] = serde_json::json!([]);
        empty["agents"] = serde_json::json!([]);
        docs.push((
            "empty",
            serde_json::from_value(empty).expect("empty shapes parse"),
        ));
        let mut errored = value.clone();
        errored["needs_you"] = serde_json::json!({"error": "boom"});
        errored["agents"] = serde_json::json!({"error": "boom"});
        docs.push((
            "errored",
            serde_json::from_value(errored).expect("error shapes parse"),
        ));
        docs
    }

    /// The sweep peek pane: a title plus thirty body lines, so the
    /// scrolled offsets 0 to end all draw distinctly.
    fn sweep_peek() -> Vec<Vec<CellSeg>> {
        let mut peek = vec![vec![CellSeg::plain(
            "Peek: repo-a#900 worker (following)".to_string(),
            Tone::Text,
        )]];
        peek.extend((0..30).map(|n| {
            vec![CellSeg::plain(
                format!("19:40:{n:02} sweep tail line {n}"),
                Tone::Text,
            )]
        }));
        peek
    }

    /// One swept frame: build it with its peek offset, pin its
    /// height, and hold every ledger invariant for its tag. The peek
    /// rows arrive unscrolled with the offset alongside, the same
    /// pair the draw path assembles.
    #[allow(clippy::too_many_arguments)]
    fn assert_swept_frame(
        name: &str,
        doc: &Snapshot,
        focus: Pane,
        need_cursor: usize,
        selected: Option<&str>,
        peek_full: &[Vec<CellSeg>],
        peek_scroll: usize,
        width: usize,
        height: u16,
    ) {
        let wide = crate::ledger::wide_columns(width);
        // Peek focus only parks on a drawn peek; the app moves
        // focus off a closing peek, so that state is unreachable.
        if focus == Pane::Peek && (peek_full.is_empty() || width < 120) {
            return;
        }
        // The rows arrive unscrolled the way the draw path assembles
        // them: the title rides first with the full body behind it,
        // the offset alongside naming the rows hidden above.
        let peek: Vec<Vec<CellSeg>> = peek_full.to_vec();
        let peek_total = peek_full.len().saturating_sub(1);
        let state = HomeState {
            focus,
            need_cursor,
            fold_ended: false,
            ..HomeState::default()
        };
        let frame = home_frame_with_scroll(
            &state,
            Some(doc),
            selected,
            3,
            crate::render::Outage::Live { read_s: None },
            width as u16,
            height,
            false,
            &peek,
            None,
            peek_scroll,
            true,
            "",
            true,
        );
        let tag = format!(
            "{name} {width}x{height} {focus:?} cursor={need_cursor} selected={selected:?} \
             scroll={peek_scroll}"
        );
        // The frame never overflows: header, body and hint bar fit
        // the height (taller screens leave blank rows the draw path
        // never paints).
        assert!(
            frame.flatten().len() <= height as usize,
            "{tag}: no overflow, got {}",
            frame.flatten().len()
        );
        // The floor invariant binds only with room for every floor
        // (plus a detail row and every chrome): smaller screens
        // starve tables by design, naming the hidden rows instead.
        // Stacked widths keep the narrow ticket's own minimums.
        let floor = if wide { 4 } else { 3 };
        let body = (height as usize).saturating_sub(frame.header.len() + 1);
        let mut required = (floor + 1 + 4) * 2;
        if !frame.peek_title.is_empty() {
            required += 1 + 3;
        }
        let roomy = width >= 80 && body >= required;
        assert_ledger_frame(
            &frame,
            doc,
            false,
            false,
            wide,
            peek_total,
            peek_scroll,
            width,
            &tag,
            roomy,
            floor,
        );
    }

    /// Cursor samples for a sweep doc: both ends and the middle. The
    /// exhaustive run below owns every offset 0 to end at the short
    /// height on the two ledger sizes; elsewhere three samples keep
    /// the windows sliding on every size without paying for every
    /// offset twice.
    fn sweep_cursors(len: usize) -> Vec<usize> {
        if len == 0 {
            return vec![0];
        }
        let mut cursors = vec![0, len / 2, len];
        cursors.sort_unstable();
        cursors.dedup();
        cursors
    }

    /// Ledger frames over every width 40 to 160: the column fitting
    /// and the shared-junction math move with the width, so every
    /// width draws at one height on every sweep doc, with peek open
    /// and closed where it draws. (The offsets sweep below owns the
    /// heights and every scroll; the narrow tiers keep their own
    /// heights 12 to 50.) Widths below 60 keep the narrow tiers the
    /// narrow ticket owns; cursors and scrolls ride the middle.
    #[test]
    fn ledger_rows_hold_the_frame_over_every_width() {
        let docs = sweep_docs();
        let peek_full = sweep_peek();
        let end_scroll = peek_full.len().saturating_sub(2);
        for (name, doc) in &docs {
            let ids = visible_ids(doc, false);
            let need_len = needs_items(doc).len();
            for width in 40usize..=160 {
                if width < 60 {
                    for height in (12u16..=50).step_by(7) {
                        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Limits] {
                            let state = HomeState {
                                focus,
                                ..HomeState::default()
                            };
                            let frame = home_frame(
                                &state,
                                Some(doc),
                                None,
                                3,
                                crate::render::Outage::Live { read_s: None },
                                width as u16,
                                height,
                                false,
                                &[],
                                "",
                                true,
                            );
                            let tag = format!("{name} {width}x{height} {focus:?}");
                            assert!(
                                frame.flatten().len() <= height as usize,
                                "{tag}: no overflow"
                            );
                            let rules = usize::from(frame.needs_heavy)
                                + usize::from(frame.agents_heavy)
                                + usize::from(frame.limits_heavy)
                                + usize::from(frame.peek_heavy);
                            assert_eq!(rules, 1, "{tag}: one heavy rule");
                            assert!(
                                frame.peek_title.is_empty(),
                                "{tag}: no peek below 120 columns"
                            );
                        }
                    }
                    continue;
                }
                let mut focuses = vec![Pane::NeedsYou, Pane::Agents, Pane::Limits];
                if width >= 120 {
                    focuses.push(Pane::Peek);
                }
                for height in [24u16] {
                    for focus in focuses.iter().copied() {
                        // The offsets sweep below owns every cursor and
                        // scroll; here one middle cursor per frame keeps
                        // every width fast, and the scrolled peek rides
                        // along only under peek focus (other panes read
                        // the same lists open and closed).
                        let need_cursor = need_len / 2;
                        let selected = ids.last().map(String::as_str);
                        let (peek, scroll) = if focus == Pane::Peek {
                            (peek_full.as_slice(), end_scroll / 2)
                        } else {
                            (&[][..], 0)
                        };
                        assert_swept_frame(
                            name,
                            doc,
                            focus,
                            need_cursor,
                            selected,
                            peek,
                            scroll,
                            width,
                            height,
                        );
                    }
                }
            }
        }
    }

    /// Ledger frames over every scroll offset: a coarse height grid
    /// (the exact-fit test below owns every height 12 to 21), every
    /// needs-you cursor 0 to end on the two ledger sizes at the short
    /// height, the scrolled peek ends beside the unmoved pane (the
    /// width sweep pins the middle scroll), selections at both ends,
    /// at the tier boundaries and the wide interior, so above plus
    /// drawn plus below equals every total on every sweep doc. The
    /// grid stays coarse on purpose: the full suite must stay under
    /// ten seconds in a debug build on a shared host.
    #[test]
    fn ledger_rows_hold_their_counts_over_every_offset() {
        let docs = sweep_docs();
        let peek_full = sweep_peek();
        let body_len = peek_full.len().saturating_sub(1);
        let heights: Vec<u16> = vec![12, 16, 20, 24, 30, 40, 50];
        for (name, doc) in &docs {
            let ids = visible_ids(doc, false);
            let need_len = needs_items(doc).len();
            // Every cursor 0 to end on the two ledger sizes at a
            // short and a tall height; every other size and height
            // samples the ends and the middle, so the whole 12 to 50
            // range still draws on every width.
            for width in [60usize, 79, 80, 100, 119, 120, 160] {
                let ledger_size = width == 80 || width == 120;
                let mut focuses = vec![Pane::NeedsYou, Pane::Agents, Pane::Limits];
                if width >= 120 {
                    focuses.push(Pane::Peek);
                }
                for height in heights.iter().copied() {
                    // Exhaustive cursors run once, at the short
                    // height where every window binds; elsewhere the
                    // ends and the middle sample each side. Counts
                    // never depend on the selection, so the
                    // exhaustive run parks it at none.
                    let exhaustive = ledger_size && height == 12;
                    let cursors: Vec<usize> = if exhaustive {
                        (0..=need_len).collect()
                    } else {
                        sweep_cursors(need_len)
                    };
                    for focus in focuses.iter().copied() {
                        for need_cursor in cursors.iter().copied() {
                            let selections: Vec<Option<&str>> = if ids.is_empty() || exhaustive {
                                vec![None]
                            } else {
                                vec![None, Some(ids[ids.len() - 1].as_str())]
                            };
                            for selected in selections {
                                assert_swept_frame(
                                    name,
                                    doc,
                                    focus,
                                    need_cursor,
                                    selected,
                                    &[],
                                    0,
                                    width,
                                    height,
                                );
                                if width >= 120 {
                                    // Both peek ends scroll under peek
                                    // focus; other panes sample one
                                    // mid scroll, since the peek
                                    // counts assert on every frame.
                                    let scrolls: &[usize] = if focus == Pane::Peek {
                                        &[0, body_len.saturating_sub(1)]
                                    } else {
                                        &[(peek_full.len().saturating_sub(2)) / 2]
                                    };
                                    for scroll in scrolls.iter().copied() {
                                        assert_swept_frame(
                                            name,
                                            doc,
                                            focus,
                                            need_cursor,
                                            selected,
                                            &peek_full,
                                            scroll,
                                            width,
                                            height,
                                        );
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    /// `--plain` prints the live frame: for every sweep doc, focus
    /// and glyph set, the tall live frame without its hint bar equals
    /// the plain print, so the one-shot print names no key and drops
    /// no row. Only fitting frames compare: a windowed frame names
    /// counts the unbounded print never needs.
    #[test]
    fn plain_prints_the_live_frame_for_every_combination() {
        let docs = sweep_docs();
        let mut compared = 0usize;
        let mut per_doc = vec![0usize; docs.len()];
        for (doc_index, (name, doc)) in docs.iter().enumerate() {
            let ids = visible_ids(doc, false);
            for focus in [Pane::NeedsYou, Pane::Agents, Pane::Limits] {
                for ascii in [false, true] {
                    for width in [60u16, 80, 100, 120, 160] {
                        let state = HomeState {
                            focus,
                            fold_ended: false,
                            ..HomeState::default()
                        };
                        let selected = ids.first().map(String::as_str);
                        let frame = home_frame_with_scroll(
                            &state,
                            Some(doc),
                            selected,
                            3,
                            crate::render::Outage::Live { read_s: None },
                            width,
                            200,
                            ascii,
                            &[],
                            None,
                            0,
                            true,
                            "",
                            true,
                        );
                        let live = frame.flatten();
                        // A fitting frame shows every row with no
                        // hidden counts: only then does the unbounded
                        // print have to match. Counts read off the
                        // border roles (a data-problem sentence may
                        // name "below" without hiding a row).
                        let fitting =
                            frame
                                .body
                                .iter()
                                .flat_map(|line| line.halves.iter())
                                .all(|half| {
                                    half.role != LineRole::Border
                                        || parse_counts(&half.text) == (0, 0)
                                })
                                && live.len() < 200;
                        if !fitting {
                            continue;
                        }
                        let plain = home_plain_lines_at_width(
                            &state,
                            Some(doc),
                            selected,
                            3,
                            crate::render::Outage::Live { read_s: None },
                            width,
                            ascii,
                            true,
                        );
                        assert_eq!(
                            plain,
                            live[..live.len() - 1],
                            "{name} {width} {focus:?} ascii={ascii}: --plain prints the live frame"
                        );
                        compared += 1;
                        per_doc[doc_index] += 1;
                    }
                }
            }
        }
        assert!(
            compared >= docs.len() * 3,
            "every doc compares at least its unfocused panes, got {compared}"
        );
        for (index, (name, _)) in docs.iter().enumerate() {
            assert!(
                per_doc[index] > 0,
                "the {name} doc compares at least one frame, got {per_doc:?}"
            );
        }
    }

    /// The split halves join back to the drawn line: the right half
    /// starts with the shared junction the left half ends with.
    #[test]
    fn split_halves_share_the_junction_for_every_border() {
        use crate::table::{pair_bottom, pair_top, pair_underline};
        let left = vec![12usize, 8, 15];
        let right = vec![14usize, 18];
        let left_outer = 12 + 8 + 15 + 3 * 3 + 1;
        let lines = vec![
            pair_top(
                "Running now (4)",
                &left,
                "Limits",
                &right,
                true,
                false,
                false,
                false,
            )
            .0,
            pair_underline(&left, &right, false, false, false),
            pair_underline(&left, &right, true, false, false),
            pair_bottom(&["1 more"], &left, &["2 more"], &right, false, false, false).0,
        ];
        for line in &lines {
            let (first, second) = split_pair(line, left_outer);
            assert_eq!(
                crate::table::display_width(first.as_str()),
                left_outer,
                "the left half keeps the junction column, got {first:?}"
            );
            assert_eq!(
                first.chars().next_back(),
                second.chars().next(),
                "the right half starts with the shared junction, got {first:?} {second:?}"
            );
            assert_eq!(
                crate::table::pair_row(&first, &second),
                *line,
                "the halves join back to the line"
            );
        }
    }

    /// Both scroll counts ride one label when rows hide on both
    /// sides, and the window arithmetic stays exact at the edges.
    #[test]
    fn scroll_labels_name_both_sides_and_windows_stay_exact() {
        assert_eq!(scroll_label(0, 0), "");
        assert_eq!(scroll_label(0, 3), words::more_below(3));
        assert_eq!(scroll_label(2, 0), words::more_above(2));
        assert_eq!(scroll_label(4, 19), "4 above, 19 below");
        // Above plus drawn plus below equals the total, at every
        // offset including the starved cap.
        for total in 0..=40usize {
            let rows: Vec<usize> = (0..total).collect();
            for cap in 0..=12usize {
                for cursor in [None].into_iter().chain((0..=total).map(Some)) {
                    let (shown, above, below) = window_capped(&rows, cursor, cap, 1);
                    assert_eq!(
                        above + shown.len() + below,
                        total,
                        "total={total} cap={cap} cursor={cursor:?}"
                    );
                    if cap > 0 && total > 0 {
                        if let Some(at) = cursor {
                            let at = at.min(total.saturating_sub(1));
                            assert!(
                                shown.contains(&at),
                                "total={total} cap={cap}: the cursor stays drawn"
                            );
                        }
                    }
                }
            }
        }
    }

    /// The fold label spans the pair side to the shared junction
    /// instead of cutting to the first column.
    #[test]
    fn fold_label_spans_to_the_junction() {
        let doc = fixture_doc();
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            let state = HomeState {
                focus: Pane::Agents,
                fold_ended: true,
                ..HomeState::default()
            };
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                height,
                false,
                &[],
                "",
                true,
            );
            let text = frame.flatten().join("\n");
            assert!(
                text.contains("○ 1 ended, za to unfold"),
                "{width}x{height}: the fold label reads whole, got {text:?}"
            );
        }
    }

    /// Sentence rows span the table and errored titles carry no
    /// count: an empty fleet names its next starts whole, an
    /// unreadable section names its failure sentence whole.
    #[test]
    fn sentences_span_and_errored_titles_carry_no_count() {
        // Empty fleet: the head and the entries span whole.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["agents"] = serde_json::json!([]);
        let empty: Snapshot = serde_json::from_value(value).expect("empty parses");
        let state = HomeState::default();
        let frame = home_frame(
            &state,
            Some(&empty),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.agents_title, "Running now (0)",
            "an empty fleet still counts its zero rows"
        );
        let agents = frame.agents_block().join("\n");
        assert!(
            agents.contains(words::NEXT_STARTS),
            "the next-starts head reads whole, got {agents:?}"
        );
        // Errored agents: no count, one spanned sentence.
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["agents"] = serde_json::json!({"error": "boom"});
        let errored: Snapshot = serde_json::from_value(value).expect("errored parses");
        let frame = home_frame(
            &state,
            Some(&errored),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.agents_title, "Running now",
            "an errored section carries no count"
        );
        let agents = frame.agents_block().join("\n");
        assert!(
            agents.contains("Data problem: boom"),
            "the failure sentence reads whole, got {agents:?}"
        );
        // Errored needs: no count either.
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["needs_you"] = serde_json::json!({"error": "boom"});
        let errored_needs: Snapshot = serde_json::from_value(value).expect("errored needs parses");
        let frame = home_frame(
            &state,
            Some(&errored_needs),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            frame.needs_title, "Needs you",
            "an errored section carries no count"
        );
        let needs = frame.needs_block().join("\n");
        assert!(
            needs.contains("Data problem: boom"),
            "the failure sentence reads whole, got {needs:?}"
        );
    }

    fn selected_none() -> Option<&'static str> {
        None
    }

    #[test]
    fn the_chip_line_shows_once_and_limits_keeps_a_meter_row() {
        // The loop chip rides the title row and the limits chips ride
        // the chip line, each named once and never again inside
        // Limits, while a meter row still reaches the small stacked
        // screen.
        let doc = fixture_doc();
        let state = HomeState::default();
        for (width, height) in [(80u16, 24u16), (60, 20)] {
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                height,
                false,
                &[],
                "",
                true,
            );
            let header = frame.header_text();
            assert_eq!(
                header.matches("Loop running").count(),
                1,
                "{width}x{height}: the loop chip shows once, got {header:?}"
            );
            let limits = frame.limits_block().join("\n");
            assert!(
                !limits.contains("Loop running"),
                "{width}x{height}: Limits names no loop chip, got {limits:?}"
            );
            if width >= 80 {
                assert!(
                    limits.contains("42%"),
                    "{width}x{height}: a meter row shows, got {limits:?}"
                );
            } else {
                // The small stacked screen collapses Limits to its
                // chrome with the scroll count naming the hidden
                // rows, so no meter row is dropped silently.
                assert!(
                    limits.contains("below") || limits.contains("above"),
                    "{width}x{height}: the collapse names its hidden rows, got {limits:?}"
                );
            }
        }
    }

    #[test]
    fn an_errored_quota_names_its_sentence_once_per_screen() {
        // The N3 rule: the stem sentence reads in the header only;
        // the provider card names the short word with the detail, so
        // "the quota section failed to build" shows exactly once on a
        // full Home render.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["quota"] = serde_json::json!({"error": "boom"});
        value["limits"]["provider"]["so_what"] = serde_json::Value::Null;
        let doc: Snapshot = serde_json::from_value(value).expect("errored quota parses");
        let state = HomeState::default();
        let text = home_lines(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert_eq!(
            text.matches("the quota section failed to build").count(),
            1,
            "the stem sentence shows once, got {text:?}"
        );
        assert!(
            text.contains("Data problem: boom"),
            "the card names the short word with the detail, got {text:?}"
        );
    }

    #[test]
    fn a_resize_moves_stranded_focus_to_a_drawn_pane() {
        // Ticket 1547: 120 to 80 with Peek focused left no heavy
        // underline until `Esc`. A resize keeps a drawn focus and
        // moves a stranded one (here Peek with no lines, like a
        // collapsed pane) to the next drawn pane.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        state.view_width = 80;
        state.view_height = 24;
        state.focus = Pane::NeedsYou;
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[], true);
        assert_eq!(state.focus, Pane::NeedsYou, "a drawn focus stays");
        state.focus = Pane::Peek;
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[], true);
        assert_eq!(
            state.focus,
            Pane::NeedsYou,
            "a stranded Peek focus moves to the next drawn pane, got {:?}",
            state.focus
        );
    }

    #[test]
    fn a_help_overlay_keeps_a_stranded_focus_put() {
        // Ticket 1592: when nothing draws (the help overlay hides
        // every block) `ensure_focus_visible` leaves focus put. The
        // stranded-Peek case above moves to Needs you without the
        // overlay; with it open the same focus stays.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        state.view_width = 80;
        state.view_height = 24;
        state.show_help = true;
        state.focus = Pane::Peek;
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[], true);
        assert_eq!(
            state.focus,
            Pane::Peek,
            "a stranded Peek focus stays put under the help overlay, got {:?}",
            state.focus
        );
        state.focus = Pane::NeedsYou;
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[], true);
        assert_eq!(
            state.focus,
            Pane::NeedsYou,
            "a drawn focus stays put under the help overlay, got {:?}",
            state.focus
        );
    }

    #[test]
    fn limits_takes_focus_only_where_it_can_show_title_rule_and_row() {
        // The one Tab/Enter predicate: the fixture draws Limits at
        // 80x24, at 60x20, and at 40x12 (where the focused narrow
        // pane keeps two meter rows beside its detail line), and
        // draws nothing with no snapshot at all.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        state.view_width = 80;
        state.view_height = 24;
        assert!(
            limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[], true),
            "the fixture draws Limits at 80x24"
        );
        state.view_width = 60;
        state.view_height = 20;
        assert!(
            limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[], true),
            "60x20 keeps the Limits title, rule and a meter row"
        );
        state.view_width = 40;
        state.view_height = 12;
        assert!(
            limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[], true),
            "40x12 keeps the Limits title, rule and meter rows"
        );
        // Pin the floor the probe sees directly: focused at 40x12
        // Limits keeps its title and rule with exactly two meter
        // rows, so the message above cannot drift back to "title
        // only", "chrome only" or "hidden entirely". No stored
        // screen shows this focused floor at this size: the sweep
        // below covers every size and focus, so this pin is the
        // acceptance record.
        let mut probed = state.clone();
        probed.focus = Pane::Limits;
        let frame = home_frame(
            &probed,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            40,
            12,
            false,
            &[],
            "",
            true,
        );
        let rule = table_rule(&frame, TableTag::Limits);
        let rows = table_rows(&frame, TableTag::Limits);
        assert!(
            !frame.limits_title.is_empty(),
            "40x12 keeps the Limits title, got {:?}",
            frame.limits_block()
        );
        assert!(
            !rule.is_empty(),
            "40x12 keeps the Limits rule, got {rule:?}"
        );
        assert_eq!(
            rows.len(),
            2,
            "40x12 keeps two meter rows under focus, got {rows:?}"
        );
        let chrome = frame.limits_block().join("\n");
        assert!(
            chrome.contains(&words::more_below(5)),
            "40x12 names the 5 rows it hides, got {chrome:?}"
        );
        assert!(
            !limits_takes_focus(&state, None, None, &[], true),
            "no snapshot draws no Limits"
        );
    }

    #[test]
    fn za_unfolds_and_folds_the_ended_rows() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = None;
        assert!(state.fold_ended);
        let folded = home_agents_block(&state, &doc, None, fixture_now(&doc), false, false);
        assert!(folded.join("\n").contains("1 ended"), "got {folded:?}");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FoldEnded,
            &[],
            true,
        );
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
        // Cursor 0 is the decision on repo-a#38: no agent row, so
        // the detail view shows the ticket instead of a jump.
        assert_eq!(need_enter_target(Some(&doc), 0, folded), NeedTarget::Detail);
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
        // Cursors 3 (stuck) and 4 (failed checks) name tickets with
        // no agent row: the detail view shows them.
        assert_eq!(need_enter_target(Some(&doc), 3, folded), NeedTarget::Detail);
        assert_eq!(need_enter_target(Some(&doc), 4, folded), NeedTarget::Detail);
        // Cursor 5 is limit-blocked: it names no ticket of its own
        // and opens Limits instead. Cursor 6 is the doctor finding:
        // the detail view shows its full why and do.
        assert_eq!(need_enter_target(Some(&doc), 5, folded), NeedTarget::Limits);
        assert_eq!(need_enter_target(Some(&doc), 6, folded), NeedTarget::Detail);
        assert_eq!(need_enter_target(Some(&doc), 99, folded), NeedTarget::None);
        assert_eq!(need_enter_target(None, 0, folded), NeedTarget::None);
    }

    #[test]
    fn every_needs_you_kind_has_a_defined_enter_target() {
        // Each kind the snapshot can send resolves to one target:
        // agent rows jump, the limit parks on Limits, and everything
        // else opens the detail view.
        use crate::model::{NeedsYou, NeedsYouItem};
        let kinds = [
            ("decision", "repo-a#38", NeedTarget::Detail),
            ("stuck", "repo-a#44", NeedTarget::Detail),
            (
                "agent-lost",
                "repo-a#41",
                NeedTarget::Agent("agent-a9".to_string()),
            ),
            (
                "agent-failed",
                "repo-a#40",
                NeedTarget::Agent("agent-a8".to_string()),
            ),
            ("ci-failed", "repo-b#5", NeedTarget::Detail),
            ("limit-blocked", "repo-a#41", NeedTarget::Limits),
            ("doctor", "deps:example-tool", NeedTarget::Detail),
        ];
        let doc = fixture_doc();
        for (kind, reference, target) in kinds {
            let cursor = needs_items(&doc)
                .iter()
                .position(|item| {
                    item.kind.as_deref() == Some(kind) && item.ref_.as_deref() == Some(reference)
                })
                .unwrap_or_else(|| panic!("fixture names a {kind} {reference} item"));
            assert_eq!(
                need_enter_target(Some(&doc), cursor, true),
                target,
                "kind {kind} has a defined Enter behaviour"
            );
        }
        // A failed agent whose ticket carries no row opens the
        // detail view instead of jumping nowhere.
        let lonely = Snapshot {
            agents: Some(Section::Data(Vec::new())),
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("agent-failed".to_string()),
                    ref_: Some("repo-a#40".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        };
        assert_eq!(
            need_enter_target(Some(&lonely), 0, true),
            NeedTarget::Detail,
            "a failed agent with no row still opens the detail view"
        );
    }

    #[test]
    fn the_decision_detail_shows_the_ticket_and_how_to_answer_it() {
        // Cursor 0 of the fixture is the decision: the detail lines
        // carry the full title, the ref and its dashboard URL, the
        // why and do in full, the label, the age and the answer
        // command that pastes.
        let doc = fixture_doc();
        let now = doc.fleet_header.as_ref().and_then(|h| h.now);
        let detail = need_detail_for(Some(&doc), 0).expect("cursor 0 names the decision");
        assert_eq!(detail.kind, "decision");
        assert_eq!(detail.ref_, "repo-a#38");
        assert_eq!(detail.link, "#/t/repo-a/38");
        let addr = crate::constants::DEFAULT_ADDR;
        let lines = need_detail_lines(Some(&doc), &detail, now, addr);
        let text = lines.join("\n");
        assert!(
            text.contains("Decision repo-a#38"),
            "the header names the kind and ref, got {text:?}"
        );
        assert!(
            text.contains("Title: Choose a cache layout"),
            "the full title shows, got {text:?}"
        );
        assert!(
            text.contains("Ticket: repo-a#38"),
            "the ticket ref shows, got {text:?}"
        );
        assert!(
            text.contains("Ticket URL: https://example.com/repo-a/38"),
            "the server-sent ticket URL shows, got {text:?}"
        );
        assert!(
            text.contains("Dashboard: http://127.0.0.1:8420/#/t/repo-a/38"),
            "the dashboard URL still shows below it, got {text:?}"
        );
        let ticket_pos = text.find("Ticket URL:").expect("ticket URL reads");
        let dash_pos = text.find("Dashboard:").expect("dashboard reads");
        assert!(
            ticket_pos < dash_pos,
            "the ticket URL reads above the dashboard line, got {text:?}"
        );
        assert!(
            text.contains("why: An Options block asks for a decision: 3 options, one recommended."),
            "the why line shows in full, got {text:?}"
        );
        assert!(
            text.contains("do: Answer on the ticket."),
            "the do line shows in full, got {text:?}"
        );
        assert!(
            text.contains("Label: needs-decision"),
            "the label that put it here shows, got {text:?}"
        );
        assert!(
            text.contains("Age: not reported"),
            "a decision with no stamp has no age to show, got {text:?}"
        );
        assert!(
            text.contains("Answer: korapy answer repo-a#38"),
            "the answer command pastes, got {text:?}"
        );
        for line in &lines {
            assert!(
                line.chars().all(|c| !c.is_control()),
                "no control byte reaches the detail, got {line:?}"
            );
        }
    }

    #[test]
    fn the_detail_view_misses_nothing_it_is_shown() {
        // A doctor item names a tool, not a ticket: the detail still
        // shows its title, why and do (the `do` text carries its own
        // install command), with no Ticket or Answer line and no
        // invented forge URL.
        let doc = fixture_doc();
        let now = doc.fleet_header.as_ref().and_then(|h| h.now);
        let cursor = needs_items(&doc)
            .iter()
            .position(|item| item.kind.as_deref() == Some("doctor"))
            .expect("fixture names a doctor item");
        let detail = need_detail_for(Some(&doc), cursor).expect("doctor resolves");
        let addr = crate::constants::DEFAULT_ADDR;
        let text = need_detail_lines(Some(&doc), &detail, now, addr).join("\n");
        assert!(
            text.contains("Doctor deps:example-tool"),
            "the doctor header shows, got {text:?}"
        );
        assert!(
            text.contains("why: example-tool is not installed"),
            "the doctor why shows in full, got {text:?}"
        );
        assert!(
            text.contains("do: install example-tool"),
            "the doctor do keeps its own command, got {text:?}"
        );
        assert!(
            !text.contains("Ticket:"),
            "a tool names no ticket, got {text:?}"
        );
        assert!(
            !text.contains("Answer:"),
            "a tool takes no gh command, got {text:?}"
        );
        assert!(
            text.contains("Dashboard: http://127.0.0.1:8420/#/limits"),
            "the dashboard route still shows, got {text:?}"
        );
        assert!(
            !text.contains("Label:"),
            "only decisions name a label, got {text:?}"
        );
        // An item that left the snapshot reads as the miss line,
        // never a stale ticket.
        let gone = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#404".to_string(),
            link: String::new(),
        };
        assert_eq!(
            need_detail_lines(Some(&doc), &gone, now, addr),
            vec![words::NEED_GONE.to_string()]
        );
        assert_eq!(
            need_detail_lines(None, &gone, now, addr),
            vec![words::NEED_GONE.to_string()]
        );
        assert_eq!(need_detail_for(Some(&doc), 99), None);
        assert_eq!(need_detail_for(None, 0), None);
    }

    #[test]
    fn the_shown_link_prefers_the_ticket_url() {
        // The fixture decision sends a ticket URL: the yank copies
        // it exactly, on any `--addr` base, and the base never leaks
        // into it.
        let doc = fixture_doc();
        let detail = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#38".to_string(),
            link: "#/t/repo-a/38".to_string(),
        };
        for addr in [crate::constants::DEFAULT_ADDR, "127.0.0.1:9999", "::1:8420"] {
            assert_eq!(
                need_link_for(Some(&doc), &detail, addr).as_deref(),
                Some("https://example.com/repo-a/38"),
                "the ticket URL yanks on {addr:?}"
            );
        }
        assert_eq!(need_link_for(None, &detail, "127.0.0.1:8420"), None);
        let gone = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#404".to_string(),
            link: String::new(),
        };
        assert_eq!(
            need_link_for(Some(&doc), &gone, "127.0.0.1:8420"),
            None,
            "an item that left the snapshot links nowhere"
        );
    }

    #[test]
    fn the_dashboard_link_follows_the_polled_address() {
        // An item that sends no ticket URL falls back to its route
        // on the `--addr` base: the default and a custom one, with
        // an unbracketed IPv6 host bracketed.
        use crate::model::{NeedsYou, NeedsYouItem};
        let doc = Snapshot {
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    title: Some("Choose a cache layout".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    url: None,
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        };
        let detail = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#38".to_string(),
            link: "#/t/repo-a/38".to_string(),
        };
        let addr = crate::constants::DEFAULT_ADDR;
        let text = need_detail_lines(Some(&doc), &detail, None, addr).join("\n");
        assert!(
            !text.contains("Ticket URL:"),
            "no sent URL reads as no ticket URL line, got {text:?}"
        );
        assert!(
            text.contains("Dashboard: http://127.0.0.1:8420/#/t/repo-a/38"),
            "the dashboard URL still shows, got {text:?}"
        );
        assert_eq!(
            need_link_for(Some(&doc), &detail, crate::constants::DEFAULT_ADDR).as_deref(),
            Some("http://127.0.0.1:8420/#/t/repo-a/38")
        );
        assert_eq!(
            need_link_for(Some(&doc), &detail, "127.0.0.1:9999").as_deref(),
            Some("http://127.0.0.1:9999/#/t/repo-a/38")
        );
        assert_eq!(
            need_link_for(Some(&doc), &detail, "::1:8420").as_deref(),
            Some("http://[::1]:8420/#/t/repo-a/38")
        );
    }

    #[test]
    fn a_hostile_ticket_url_cleans_before_it_shows_or_yanks() {
        // Control bytes in a server-sent URL never reach the detail
        // or the clipboard: the line and the yank carry the cleaned
        // text, and the yank copies exactly the line shown.
        use crate::model::{NeedsYou, NeedsYouItem};
        let hostile = "https://example.com/repo-a/\u{1b}[2J38";
        let doc = Snapshot {
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    url: Some(hostile.to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        };
        let detail = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#38".to_string(),
            link: "#/t/repo-a/38".to_string(),
        };
        let addr = crate::constants::DEFAULT_ADDR;
        let lines = need_detail_lines(Some(&doc), &detail, None, addr);
        for line in &lines {
            assert!(
                line.chars().all(|c| !c.is_control()),
                "no control byte reaches the detail, got {line:?}"
            );
        }
        let text = lines.join("\n");
        assert!(
            text.contains("Ticket URL: https://example.com/repo-a/38"),
            "the cleaned URL shows, got {text:?}"
        );
        let yanked = need_link_for(Some(&doc), &detail, addr)
            .expect("a hostile but well-schemed URL still yanks");
        assert_eq!(yanked, "https://example.com/repo-a/38");
        assert!(
            text.contains(&format!("Ticket URL: {yanked}")),
            "the yank copies exactly the line shown, got {text:?}"
        );
    }

    #[test]
    fn a_ticket_url_outside_http_never_shows() {
        // Only `http://` and `https://` display or yank: a hash
        // route, a tool name, or another scheme in `url` reads as no
        // ticket URL, and the dashboard route still reads below.
        use crate::model::{NeedsYou, NeedsYouItem};
        for bad in [
            "#/t/repo-a/38",
            "deps:example-tool",
            "ftp://example.com/repo-a/38",
            "javascript:alert(1)",
            "",
            "   ",
            "HTTP://example.com/repo-a/38",
        ] {
            let doc = Snapshot {
                needs_you: Some(Section::Data(NeedsYou {
                    items: vec![NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        link: Some("#/t/repo-a/38".to_string()),
                        url: Some(bad.to_string()),
                        ..Default::default()
                    }],
                    ..Default::default()
                })),
                ..Default::default()
            };
            let detail = NeedDetail {
                kind: "decision".to_string(),
                ref_: "repo-a#38".to_string(),
                link: "#/t/repo-a/38".to_string(),
            };
            let addr = crate::constants::DEFAULT_ADDR;
            let text = need_detail_lines(Some(&doc), &detail, None, addr).join("\n");
            assert!(
                !text.contains("Ticket URL:"),
                "{bad:?} reads as no ticket URL, got {text:?}"
            );
            assert_eq!(
                need_link_for(Some(&doc), &detail, addr).as_deref(),
                Some("http://127.0.0.1:8420/#/t/repo-a/38"),
                "{bad:?} falls back to the dashboard link"
            );
        }
    }

    #[test]
    fn duplicate_kind_and_ref_resolves_to_the_first_item() {
        // Identity is kind+ref+link, and the snapshot never sends
        // two items sharing all three: if it ever does, the first
        // in sent order wins for the lines and the link alike.
        use crate::model::{NeedsYou, NeedsYouItem};
        let item = |title: &str| NeedsYouItem {
            kind: Some("decision".to_string()),
            ref_: Some("repo-a#38".to_string()),
            title: Some(title.to_string()),
            link: Some("#/t/repo-a/38".to_string()),
            ..Default::default()
        };
        let doc = Snapshot {
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![item("first"), item("second")],
                ..Default::default()
            })),
            ..Default::default()
        };
        let detail = NeedDetail {
            kind: "decision".to_string(),
            ref_: "repo-a#38".to_string(),
            link: "#/t/repo-a/38".to_string(),
        };
        let addr = crate::constants::DEFAULT_ADDR;
        let text = need_detail_lines(Some(&doc), &detail, None, addr).join("\n");
        assert!(
            text.contains("Title: first") && !text.contains("second"),
            "the first sent item wins, got {text:?}"
        );
        assert_eq!(
            need_link_for(Some(&doc), &detail, addr).as_deref(),
            Some("http://127.0.0.1:8420/#/t/repo-a/38")
        );
    }

    #[test]
    fn empty_ref_items_keep_their_own_links() {
        // Two rows can share kind and ref when neither names a
        // ticket, so the snapshot link rides in the identity: `y`
        // with the cursor on the second row copies its own route
        // instead of the first row's, and the detail lines read
        // its own route too.
        use crate::model::{NeedsYou, NeedsYouItem};
        let item = |link: &str| NeedsYouItem {
            kind: Some("limit-blocked".to_string()),
            ref_: None,
            title: Some("quota is tight".to_string()),
            link: Some(link.to_string()),
            ..Default::default()
        };
        let doc = Snapshot {
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![item("#/limits"), item("#/t/repo-a/44")],
                ..Default::default()
            })),
            ..Default::default()
        };
        let addr = crate::constants::DEFAULT_ADDR;
        let first = need_detail_for(Some(&doc), 0).expect("cursor 0 resolves");
        let second = need_detail_for(Some(&doc), 1).expect("cursor 1 resolves");
        assert_ne!(first, second, "the link tells the two rows apart");
        assert_eq!(
            need_link_for(Some(&doc), &first, addr).as_deref(),
            Some("http://127.0.0.1:8420/#/limits")
        );
        assert_eq!(
            need_link_for(Some(&doc), &second, addr).as_deref(),
            Some("http://127.0.0.1:8420/#/t/repo-a/44"),
            "the second row yanks its own route, never the first row's"
        );
        let text = need_detail_lines(Some(&doc), &second, None, addr).join("\n");
        assert!(
            text.contains("Dashboard: http://127.0.0.1:8420/#/t/repo-a/44"),
            "the second row details its own route, got {text:?}"
        );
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
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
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
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::Help,
            &[],
            true,
        );
        assert!(state.show_help);
        let shown = home_lines(
            &state,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(shown.contains("every version 1 key"), "got {shown:?}");
        assert!(shown.contains("refetch"), "got {shown:?}");
        assert!(shown.contains(&hint_text(state.focus, 80, Some(words::DETAILS_WORD))));
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::Help,
            &[],
            true,
        );
        assert!(!state.show_help);
    }

    #[test]
    fn the_loop_chip_names_the_pause_or_countdown() {
        // The loop chip rides the title row now: the chip row below
        // carries the server verdict chips only.
        let doc = fixture_doc();
        assert_eq!(
            loop_chip(&doc),
            Some("Loop running, next pass in 3 min".to_string())
        );
        let line = chips_row(&doc, false).expect("fixture chips a line");
        for chip in [
            "2 tickets wait on a limit",
            "1 reading too old to trust",
            "1 ticket held",
        ] {
            assert!(
                line.text.contains(chip),
                "chip row names {chip:?}, got {line:?}"
            );
        }
        assert!(
            !line.text.contains("Loop running"),
            "the loop chip stays on the title row, got {line:?}"
        );
        let mut paused = fixture_doc();
        paused.holds.as_mut().unwrap().loop_state.paused = Some(true);
        assert_eq!(loop_chip(&paused), Some(words::LOOP_PAUSED.to_string()));
        let mut bare = Snapshot::default();
        bare.plan = None;
        bare.holds = None;
        assert_eq!(loop_chip(&bare), None);
        assert_eq!(chips_row(&bare, false), None);
    }

    #[test]
    fn the_chip_row_names_every_sent_verdict_chip_in_order() {
        let doc = fixture_doc();
        let line = chips_row(&doc, false).expect("fixture chips a line");
        let mut at = 0;
        for chip in [
            "2 tickets wait on a limit",
            "1 reading too old to trust",
            "1 ticket held",
        ] {
            let found = line.text.find(chip).expect("verdict chip placed");
            assert!(found >= at, "chip row keeps document order, got {line:?}");
            at = found;
        }
    }

    #[test]
    fn a_paused_loop_without_a_plan_still_chips_paused() {
        // The web `loopChip` names the holds pause before it ever
        // reads `plan`: a missing plan section must not drop the
        // paused chip.
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = Some(true);
        doc.plan = None;
        assert!(doc.plan.is_none(), "plan reads as missing");
        assert_eq!(loop_chip(&doc), Some(words::LOOP_PAUSED.to_string()));
        let line = chips_row(&doc, false).expect("verdict chips still draw");
        assert!(
            line.text.contains("1 ticket held"),
            "the chip row keeps its verdict chips, got {line:?}"
        );
    }

    #[test]
    fn a_paused_drive_without_holds_still_chips_paused() {
        // Same rule for the drive pause when `holds` itself is
        // missing: the web names the pause with no plan needed.
        let mut doc = fixture_doc();
        doc.holds = None;
        if let Some(Section::Data(drive)) = doc.drive.as_mut() {
            drive["paused"] = serde_json::json!(true);
        }
        assert!(doc.holds.is_none(), "holds reads as missing");
        assert_eq!(loop_chip(&doc), Some(words::LOOP_PAUSED.to_string()));
        let line = chips_row(&doc, false).expect("verdict chips still draw");
        assert!(
            line.text.contains("1 ticket held"),
            "the chip row keeps its verdict chips, got {line:?}"
        );
    }

    #[test]
    fn a_paused_loop_chips_paused_and_unknown_tones_stay_off() {
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = Some(true);
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("brand-new".to_string()),
                text: Some("a tone the table never saw".to_string()),
            });
            limits.verdict.push(crate::model::VerdictChip {
                tone: None,
                text: Some("a chip with no tone".to_string()),
            });
        }
        assert_eq!(loop_chip(&doc), Some(words::LOOP_PAUSED.to_string()));
        let line = chips_row(&doc, false).expect("known chips still draw");
        assert!(
            line.text.contains("1 ticket held"),
            "the known chips survive the unknown tones, got {line:?}"
        );
        assert!(
            !line.text.contains("brand-new") && !line.text.contains("no tone"),
            "an unknown tone stays off the screen, got {line:?}"
        );
    }

    #[test]
    fn a_server_loop_pause_chip_never_doubles_the_derived_chip() {
        // The server repeats the loop pause inside `limits.verdict`,
        // so a real paused snapshot would name the pause twice
        // without the skip: once on the title row, once verbatim.
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = Some(true);
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some(words::LOOP_PAUSED.to_string()),
            });
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some("1 ticket held".to_string()),
            });
        }
        let line = chips_row(&doc, false).expect("verdict chips still draw");
        assert!(
            !line.text.contains(words::LOOP_PAUSED),
            "the pause stays off the chip row, got {line:?}"
        );
        assert!(
            line.text.contains("1 ticket held"),
            "held-ticket chips keep their place, got {line:?}"
        );
        let frame = home_frame(
            &HomeState::default(),
            Some(&doc),
            selected_none(),
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let header = frame.header_text();
        assert_eq!(
            header.matches(words::LOOP_PAUSED).count(),
            1,
            "the pause names once per screen, got {header:?}"
        );
    }

    #[test]
    fn a_server_frozen_chip_never_doubles_the_derived_pause() {
        // Frozen reads as the derived `Loop paused` chip, so the
        // server's frozen verdict text stays off the chip row.
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = None;
        doc.holds.as_mut().unwrap().loop_state.frozen = Some(true);
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some(words::LOOP_FROZEN.to_string()),
            });
        }
        assert_eq!(loop_chip(&doc), Some(words::LOOP_PAUSED.to_string()));
        let line = chips_row(&doc, false).expect("verdict chips still draw");
        assert!(
            !line.text.contains(words::LOOP_FROZEN),
            "frozen names the pause once, got {line:?}"
        );
    }

    #[test]
    fn a_blank_verdict_chip_stays_off_the_chip_row() {
        // The empty-text skip is defensive: the server never sends
        // a blank chip, but an empty, whitespace-only, or
        // control-only verdict text must never draw a glyph with no
        // words beside it.
        let mut doc = fixture_doc();
        if let Some(limits) = doc.limits.as_mut() {
            for text in ["", "   ", "\u{7}\u{1b}"] {
                limits.verdict.push(crate::model::VerdictChip {
                    tone: Some("held".to_string()),
                    text: Some(text.to_string()),
                });
            }
        }
        let line = chips_row(&doc, false).expect("verdict chips still draw");
        let plain = chips_row(&fixture_doc(), false).expect("fixture chips a line");
        assert_eq!(
            line, plain,
            "blank verdict texts add no chip, got {line:?} vs {plain:?}"
        );
        assert!(
            line.text.contains("1 ticket held"),
            "real chips keep their place, got {line:?}"
        );
    }

    #[test]
    fn a_cut_ref_without_why_or_do_still_names_the_full_ref() {
        // A left-truncated ref on an item with empty why/do reads
        // nowhere without its own detail line: the cell cuts the
        // repo, so the foot line carries the full ref.
        let mut doc = fixture_doc();
        if let Some(Section::Data(needs)) = doc.needs_you.as_mut() {
            let item = &mut needs.items[1];
            item.ref_ = Some("a-very-long-repository-name#4242".to_string());
            item.why = None;
            item.do_ = None;
        }
        assert!(
            crate::ledger::needs_detail(&needs_items(&doc)[1], false, true).is_none(),
            "the item carries no why, do or options"
        );
        let mut state = HomeState::default();
        state.need_cursor = 1;
        let frame = home_frame(
            &state,
            Some(&doc),
            selected_none(),
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let needs = frame.needs_block().join("\n");
        assert!(
            needs.contains("a-very-long-repository-name#4242"),
            "the foot line names the cut ref in full, got {needs:?}"
        );
    }

    #[test]
    fn a_running_loop_keeps_a_verbatim_pause_text_it_did_not_derive() {
        // The skip only applies when the derived chip is present: a
        // running loop leaves a server pause text alone.
        let mut doc = fixture_doc();
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some(words::LOOP_PAUSED.to_string()),
            });
        }
        let line = chips_row(&doc, false).expect("running loop chips a line");
        assert!(
            line.text.contains(words::LOOP_PAUSED),
            "no derived chip means no skip, got {line:?}"
        );
    }

    #[test]
    fn data_problems_name_each_unreadable_section() {
        let doc = fixture_doc();
        assert!(data_problems(&doc).is_empty());
        let mut broken = fixture_doc();
        broken.agents = Some(Section::Error {
            error: Some("boom".to_string()),
        });
        broken.needs_you = Some(Section::Error {
            error: Some("boom".to_string()),
        });
        let lines = data_problems(&broken);
        assert_eq!(lines.len(), 2, "got {lines:?}");
        assert!(lines[0].contains("agents"), "got {lines:?}");
        assert!(lines[1].contains("needs you"), "got {lines:?}");
        assert!(
            !lines[1].contains("needs_you"),
            "no raw section key reaches the screen, got {lines:?}"
        );
        // Ticket 1547: an errored box carries only the short word plus
        // the detail (like the limits cards), never a third generic
        // sentence. The header line already names the section once.
        let needs = home_needs_block(&HomeState::default(), &broken, None, false, false).join("\n");
        assert!(needs.contains("Data problem: boom"), "got {needs:?}");
        assert!(
            !needs.contains(words::LIST_FAILED),
            "no third generic sentence, got {needs:?}"
        );
        let agents =
            home_agents_block(&HomeState::default(), &broken, None, None, false, false).join("\n");
        assert!(
            agents.contains("Data problem: boom"),
            "an agents error reads its detail once, got {agents:?}"
        );
        assert!(
            !agents.contains(words::AGENTS_FAILED),
            "no third generic sentence, got {agents:?}"
        );
    }

    #[test]
    fn an_errored_section_names_its_section_once() {
        // Ticket 1547: verdict, data-problem line and box sentence once
        // read the same failure three ways. The section name now reads
        // once (the header stem); the box carries only the short word
        // plus detail, and the verdict fallback names no section.
        let mut broken = fixture_doc();
        broken.needs_you = Some(Section::Error {
            error: Some("boom".to_string()),
        });
        let text = home_lines(
            &HomeState::default(),
            Some(&broken),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert_eq!(
            text.matches("needs you").count(),
            1,
            "the section name reads once, got {text:?}"
        );
        assert!(
            !text.contains("needs_you"),
            "no raw section key reaches the screen, got {text:?}"
        );
        assert!(
            text.contains("Data problem: boom"),
            "the box carries the detail, got {text:?}"
        );
    }

    fn fixture_with_error(section: &str) -> Snapshot {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value[section] = serde_json::json!({"error": "boom"});
        serde_json::from_value(value).expect("error shape parses")
    }

    #[test]
    fn every_error_section_reports_its_data_problem_line_in_order() {
        // The `ERROR_SECTIONS` from `snapshot.py` minus `pipeline`,
        // whose error always rides with the tickets error it
        // mirrors: each error body deserializes as the error variant
        // and names its line. `github` rides along in its
        // `HOME_SECTIONS` position (the web checks it for an error
        // body too), so a joint failure prints quota before github.
        for section in [
            "agents",
            "quota",
            "capacity",
            "resources",
            "disk",
            "drive",
            "tickets",
            "projects",
            "needs_you",
        ] {
            let doc = fixture_with_error(section);
            assert!(
                doc.section_is_error(section),
                "{section} error body parses as the error variant"
            );
            let lines = data_problems(&doc);
            assert_eq!(
                lines.len(),
                1,
                "{section} names exactly one line, got {lines:?}"
            );
            assert!(
                lines[0].contains(words::section_word(section)),
                "{section} error names its section, got {lines:?}"
            );
            assert!(
                !lines[0].contains("needs_you"),
                "no raw section key reaches the screen, got {lines:?}"
            );
        }
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["quota"] = serde_json::json!({"error": "boom"});
        value["github"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("error shapes parse");
        let lines = data_problems(&doc);
        assert_eq!(lines.len(), 2, "one line per failed source, got {lines:?}");
        assert!(
            lines[0].contains("quota") && lines[1].contains("github"),
            "github prints in HOME_SECTIONS position, got {lines:?}"
        );
    }

    #[test]
    fn every_panel_section_reads_unknown_without_a_data_problem() {
        // The five `PANEL_SECTIONS` from `snapshot.py` never error:
        // each unknown shape parses and prints no data-problem line.
        let cases: [(&str, serde_json::Value); 5] = [
            (
                "attention",
                serde_json::json!({
                    "state": "unknown",
                    "needs_decision": "unknown",
                    "ready_to_merge": "unknown",
                    "research": "unknown",
                    "doctor_failing": "unknown",
                    "held_attention": "unknown",
                    "items": "unknown",
                }),
            ),
            (
                "plan",
                serde_json::json!({
                    "state": "unknown",
                    "next": "unknown",
                    "waits": "unknown",
                    "next_pass_in_s": "unknown",
                }),
            ),
            (
                "github",
                serde_json::json!({"buckets": {"rest": null, "graphql": null}}),
            ),
            (
                "holds",
                serde_json::json!({"loop": {"paused": "unknown", "frozen": "unknown"}}),
            ),
            ("limits", serde_json::Value::Null),
        ];
        for (section, body) in cases {
            let text =
                std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
                    .expect("fixture reads");
            let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
            value[section] = body;
            let doc: Snapshot = serde_json::from_value(value).expect("unknown shape parses");
            // `limits` reads as missing here, which is its unknown
            // shape: every card shows the no-reading value.
            if section == "limits" {
                assert!(doc.limits.is_none(), "limits reads as missing");
            }
            let lines = data_problems(&doc);
            assert!(
                lines.iter().all(|line| !line.contains(section)),
                "{section} unknown names no line, got {lines:?}"
            );
        }
    }

    #[test]
    fn home_sections_follow_the_web_home_view() {
        // The TUI list mirrors the web Home `HOME_SECTIONS` order,
        // plus `projects` (an `ERROR_SECTIONS` member with no web
        // Home slot): the parity below names that gap explicitly
        // instead of hiding it.
        let text = std::fs::read_to_string(repo_root().join("src/korapy/web/next/home.js"))
            .expect("home.js reads");
        let start = text.find("HOME_SECTIONS").expect("HOME_SECTIONS named");
        let rest = &text[start..];
        let end = rest.find(']').expect("HOME_SECTIONS closes");
        let slice = &rest[..end];
        for section in HOME_SECTIONS {
            if section == "projects" {
                assert!(
                    !slice.contains(&format!("\"{section}\"")),
                    "projects stays the documented TUI-only extra"
                );
                continue;
            }
            assert!(
                slice.contains(&format!("\"{section}\"")),
                "the web Home reads {section}"
            );
        }
    }

    #[test]
    fn home_lines_pin_the_verdict_order_and_hint_at_both_widths() {
        let doc = fixture_doc();
        for width in [80u16, 120u16] {
            let mut state = HomeState::default();
            state.focus = Pane::Agents;
            let shown = home_lines(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                24,
                false,
                &[],
                "",
                true,
            );
            let text = shown.join("\n");
            assert!(
                text.contains("7 things need you (2 running, 1 waiting, 1 held)."),
                "width {width}: verdict sentence verbatim, got {text:?}"
            );
            assert!(
                text.contains("data as of 19:42:16, 3 s ago"),
                "width {width}: freshness from the snapshot now, got {text:?}"
            );
            // Scope to the Running-now block: the same refs appear
            // in the Needs-you items, and the wide layout zips both
            // columns onto shared lines.
            let now = doc.fleet_header.as_ref().and_then(|h| h.now);
            let running =
                home_agents_block(&state, &doc, Some("agent-b2"), now, false, false).join("\n");
            let positions = ["repo-a#41", "repo-b#7", "repo-a#42", "repo-a#40"]
                .iter()
                .map(|r| running.find(r).unwrap_or(usize::MAX))
                .collect::<Vec<_>>();
            let mut ordered = positions.clone();
            ordered.sort();
            assert_eq!(
                positions, ordered,
                "width {width}: snapshot order, got {running:?}"
            );
            assert!(
                text.contains(&hint_text(state.focus, width, Some(words::OPEN_WORD))),
                "width {width}: hint bar, got {text:?}"
            );
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                24,
                false,
                &[],
                "",
                true,
            );
            let selected = table_selected(&frame, TableTag::Agents);
            assert_eq!(
                selected.len(),
                1,
                "width {width}: one selected row on its focused pane, got {selected:?}"
            );
            assert!(
                selected[0].contains("repo-b#7"),
                "width {width}: selected row is repo-b#7, got {selected:?}"
            );
        }
    }

    #[test]
    fn the_cursor_mark_shows_only_in_the_focused_pane() {
        // Focus is never colour alone and never a stray mark: the
        // cursor shows in the focused pane only, beside the heavy
        // rule under its title.
        let doc = fixture_doc();
        let state = HomeState::default();
        assert_eq!(state.focus, Pane::NeedsYou);
        let text = home_lines(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            text.contains("\u{25c6} Decision"),
            "needs-you draws its cursor row, got {text:?}"
        );
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert!(frame.needs_heavy);
        assert!(!frame.agents_heavy);
        assert!(
            table_rule(&frame, TableTag::Needs).contains('\u{2501}'),
            "unicode rule is the heavy run, got {:?}",
            table_rule(&frame, TableTag::Needs)
        );
        let needs_selected = table_selected(&frame, TableTag::Needs);
        assert_eq!(
            needs_selected.len(),
            1,
            "needs-you selects its cursor row, got {needs_selected:?}"
        );
        assert!(
            needs_selected[0].contains("Decision"),
            "needs-you selects its cursor row, got {needs_selected:?}"
        );
        assert!(
            table_selected(&frame, TableTag::Agents).is_empty(),
            "agents stays unselected while needs-you holds focus"
        );
        let mut agents = HomeState::default();
        agents.focus = Pane::Agents;
        let frame = home_frame(
            &agents,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert!(frame.agents_heavy);
        assert!(!frame.needs_heavy);
        let ascii = home_frame(
            &agents,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            true,
            &[],
            "",
            true,
        );
        assert!(
            table_rule(&ascii, TableTag::Agents).contains('='),
            "ASCII rule mirrors the heavy run, got {:?}",
            table_rule(&ascii, TableTag::Agents)
        );
        let text = home_lines(
            &agents,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            text.contains("repo-b#7"),
            "agents draws the selection on its focused pane, got {text:?}"
        );
        let focused_selected = table_selected(&frame, TableTag::Agents);
        assert_eq!(
            focused_selected.len(),
            1,
            "agents selects one row on its focused pane, got {focused_selected:?}"
        );
        assert!(
            focused_selected[0].contains("repo-b#7"),
            "agents selects the selected row, got {focused_selected:?}"
        );
        assert!(
            table_selected(&frame, TableTag::Needs).is_empty(),
            "needs-you stays unselected while agents holds focus"
        );
    }

    #[test]
    fn the_pane_scrolls_to_follow_the_cursor() {
        // At 80x12 the Needs-you rows overflow: the header stays and
        // the window slides so the cursor row is always visible.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        let mut selected = None;
        let text = home_lines(
            &state,
            Some(&doc),
            selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            12,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            text.contains("host-1  data as of"),
            "the title row stays fixed, got {text:?}"
        );
        assert!(
            text.contains("\u{25c6} Decision"),
            "cursor 0 shows at the top, got {text:?}"
        );
        let top_frame = home_frame(
            &state,
            Some(&doc),
            selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            12,
            false,
            &[],
            "",
            true,
        );
        let top_selected = table_selected(&top_frame, TableTag::Needs);
        assert_eq!(
            top_selected.len(),
            1,
            "cursor 0 selects one row, got {top_selected:?}"
        );
        for _ in 0..6 {
            on_action(
                &mut state,
                &mut selected,
                Some(&doc),
                Action::MoveDown,
                &[],
                true,
            );
        }
        assert_eq!(state.need_cursor, 6);
        let scrolled = home_lines(
            &state,
            Some(&doc),
            selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            12,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            scrolled.contains("host-1  data as of"),
            "the title row stays fixed while scrolling, got {scrolled:?}"
        );
        assert!(
            !scrolled.contains("Decision repo-a#38"),
            "the top rows scroll away, got {scrolled:?}"
        );
        let scrolled_frame = home_frame(
            &state,
            Some(&doc),
            selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            12,
            false,
            &[],
            "",
            true,
        );
        let scrolled_selected = table_selected(&scrolled_frame, TableTag::Needs);
        assert_eq!(
            scrolled_selected.len(),
            1,
            "the cursor row stays selected, got {scrolled_selected:?}"
        );
        assert!(
            scrolled.contains(scrolled_selected[0].as_str()),
            "the cursor row stays visible, got {scrolled:?}"
        );
        assert!(
            scrolled
                .lines()
                .last()
                .is_some_and(|hint| hint.contains("Tab")),
            "the hint bar stays on the bottom row, got {scrolled:?}"
        );
    }

    #[test]
    fn the_peek_pane_stays_full_at_the_end_and_names_follow_honestly() {
        // At the end the pane is full (no blank rows inside the box)
        // for every peek length 1 to 60 and every pane height: the
        // tail window draws what the head window draws, with exact
        // counts and nothing below. Off the top a tracking title
        // reads scrolled with the rows hidden above; `following`
        // shows at the fresh top and with the tail visible.
        let doc = fixture_doc();
        for len in 1..=60usize {
            let mut peek = vec![prow("Peek: repo-a#900 worker (following)")];
            peek.extend((0..len).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
            for height in [12u16, 24, 40] {
                let state = HomeState {
                    focus: Pane::Peek,
                    ..HomeState::default()
                };
                let build = |scroll: usize| {
                    home_frame_with_scroll(
                        &state,
                        Some(&doc),
                        None,
                        3,
                        crate::render::Outage::Live { read_s: None },
                        120,
                        height,
                        false,
                        &peek,
                        None,
                        scroll,
                        true,
                        "",
                        true,
                    )
                };
                let head = build(0);
                // The end parks through the same clamp the `G` key
                // shares with the frame: no raw offset reaches the
                // window unclamped.
                let end = crate::peek::clamp_visible(
                    crate::popup::TAIL_SCROLL,
                    peek.len().saturating_sub(1),
                    head.peek_visible.max(1),
                );
                let tail = build(end);
                let tag = format!("len={len} height={height}");
                if tail.peek_title.is_empty() {
                    // Starved of every row, the pane hides with its
                    // title: the head hides with it, and the counts
                    // wait for a taller screen.
                    assert!(
                        head.peek_title.is_empty(),
                        "{tag}: a hidden tail hides its head too"
                    );
                    continue;
                }
                assert_eq!(
                    table_rows(&tail, TableTag::Peek).len(),
                    table_rows(&head, TableTag::Peek).len(),
                    "{tag}: the tail window draws what the head window draws"
                );
                let border_of = |frame: &HomeFrame| {
                    frame
                        .body
                        .iter()
                        .flat_map(|line| line.halves.iter())
                        .find(|half| half.table == TableTag::Peek && half.role == LineRole::Border)
                        .expect("the peek box closes")
                        .text
                        .clone()
                };
                let (tail_above, tail_below) = parse_counts(&border_of(&tail));
                assert_eq!(
                    tail_below, 0,
                    "{tag}: nothing hides below the tail, got {tail_above} above"
                );
                assert_eq!(
                    tail_above + table_rows(&tail, TableTag::Peek).len(),
                    len,
                    "{tag}: tail counts stay exact"
                );
                assert!(
                    tail.peek_title.contains("(following)"),
                    "{tag}: the tail reads following, got {:?}",
                    tail.peek_title
                );
                // The fresh top reads following until the person
                // scrolls, even with a cut tail: no scroll means no
                // scrolled title.
                let (head_above, head_below) = parse_counts(&border_of(&head));
                if head_below > 0 {
                    assert!(
                        head.peek_title.contains("(following)"),
                        "{tag}: the fresh top reads following, got {:?}",
                        head.peek_title
                    );
                    assert_eq!(head_above, 0, "{tag}: nothing hides above the fresh top");
                }
                // Off the top a tracking pane reads scrolled with
                // its offset: below names the cut rows, so following
                // never shows there.
                let mid = build(len / 2);
                let (mid_above, mid_below) = parse_counts(&border_of(&mid));
                if mid_below > 0 {
                    assert!(
                        mid.peek_title
                            .contains(&format!("(scrolled, {mid_above} above)")),
                        "{tag}: off the tail the pane names its offset, got {:?}",
                        mid.peek_title
                    );
                }
            }
        }
    }

    #[test]
    fn a_parked_tail_request_frames_as_the_tail() {
        // Ticket 1547 re-review finding: `on_fetched` parks
        // `TAIL_SCROLL` while a `G` tail request waits out its retarget
        // fetch. The frame must window-clamp that raw offset onto the
        // tail: slicing with `min(len)` reads past the end and draws
        // an empty peek pane on Home until the next scroll key.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-a#900 worker (following)")];
        peek.extend((0..20).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let state = HomeState {
            focus: Pane::Peek,
            ..HomeState::default()
        };
        let build = |scroll: usize| {
            home_frame_with_scroll(
                &state,
                Some(&doc),
                None,
                3,
                crate::render::Outage::Live { read_s: None },
                120,
                40,
                false,
                &peek,
                None,
                scroll,
                true,
                "",
                true,
            )
        };
        let head = build(0);
        assert!(!head.peek_title.is_empty(), "the peek pane draws at 120x40");
        let end = crate::peek::clamp_visible(
            crate::popup::TAIL_SCROLL,
            peek.len().saturating_sub(1),
            head.peek_visible.max(1),
        );
        let raw = build(crate::popup::TAIL_SCROLL);
        let tail = build(end);
        assert_eq!(
            table_rows(&raw, TableTag::Peek),
            table_rows(&tail, TableTag::Peek),
            "a raw parked tail windows onto the tail"
        );
        assert!(
            !table_rows(&raw, TableTag::Peek).is_empty(),
            "the tail draws rows, never an empty pane"
        );
        assert!(
            raw.peek_title.contains("(following)"),
            "the visible tail reads following, got {:?}",
            raw.peek_title
        );
    }

    #[test]
    fn a_following_retarget_frames_the_tail() {
        // A following retarget opens at the tail: the frame windows
        // the parked tail offset onto the newest rows and keeps
        // `following` with nothing below, never the oldest entry
        // with a cut tail.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-a#900 worker (following)")];
        peek.extend((0..20).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let state = HomeState {
            focus: Pane::Peek,
            ..HomeState::default()
        };
        let frame = home_frame_with_scroll(
            &state,
            Some(&doc),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            false,
            &peek,
            None,
            crate::popup::TAIL_SCROLL,
            true,
            "",
            true,
        );
        assert!(
            !frame.peek_title.is_empty(),
            "the peek pane draws at 120x40"
        );
        let border = frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .find(|half| half.table == TableTag::Peek && half.role == LineRole::Border)
            .expect("the peek box closes")
            .text
            .clone();
        let (above, below) = parse_counts(&border);
        assert_eq!(below, 0, "nothing hides below the tail, got {above} above");
        assert!(
            frame.peek_title.contains("(following)"),
            "the tail reads following, got {:?}",
            frame.peek_title
        );
        let rows = table_rows(&frame, TableTag::Peek);
        let last = rows.last().expect("the tail draws rows");
        assert!(
            last.contains("tail line 19"),
            "the tail window shows the newest entry, got {last:?}"
        );
    }

    #[test]
    fn an_attached_peek_top_carries_the_pair_junction() {
        // The reviewer's repro at 120x40 (`Tab`, `za`, `p`, `Tab`):
        // focus on Limits with Peek open, nothing folded and nothing
        // hidden, so the pair shares its bottom row with the peek
        // top. The split column reads `┴` (`+` in ASCII) on the
        // joining row, closing the pair above, in both glyph sets.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-a#41 worker (following)")];
        peek.extend((0..3).map(|n| prow(&format!("19:40:0{n} tail line {n}"))));
        for ascii in [false, true] {
            // `za` unfolds the ended agent first: no fold label, no
            // scroll counts, so the pair shares its bottom row.
            let state = HomeState {
                focus: Pane::Limits,
                fold_ended: false,
                ..HomeState::default()
            };
            let frame = home_frame_with_scroll(
                &state,
                Some(&doc),
                None,
                3,
                crate::render::Outage::Live { read_s: None },
                120,
                40,
                ascii,
                &peek,
                None,
                0,
                true,
                "",
                true,
            );
            let tag = format!("120x40 ascii={ascii}");
            // The pair draws with no bottom border of its own: the
            // peek top below is the shared row.
            assert!(
                frame
                    .body
                    .iter()
                    .flat_map(|line| line.halves.iter())
                    .all(|half| half.role != LineRole::Border
                        || !matches!(half.table, TableTag::Agents | TableTag::Limits)),
                "{tag}: the pair shares its bottom row"
            );
            let left_outer = frame
                .body
                .iter()
                .find_map(|line| (line.halves.len() == 2).then_some(line.left_width))
                .expect("the side-by-side pair joins");
            let joining = frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .find(|half| half.table == TableTag::Peek && half.role == LineRole::Title)
                .expect("the peek top opens on the shared row");
            assert_eq!(
                char_at_display(&joining.text, left_outer.saturating_sub(1)),
                Some(if ascii { '+' } else { '┴' }),
                "{tag}: the joining row carries the shared junction, got {:?}",
                joining.text
            );
        }
    }

    #[test]
    fn probe_numbers() {
        let doc = fixture_doc();
        let mut long = vec![prow("Peek: repo-b#7 worker running (following)")];
        long.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let mut short = vec![prow("Peek: repo-b#7 worker running (following)")];
        short.extend((0..3).map(|n| prow(&format!("19:40:0{n} tail line {n}"))));
        for (width, height, focus, fold, peek) in [
            (80u16, 24u16, Pane::NeedsYou, true, "closed"),
            (80u16, 24u16, Pane::Agents, false, "long"),
            (60u16, 20u16, Pane::NeedsYou, false, "closed"),
            (60u16, 20u16, Pane::Agents, false, "short"),
            (60u16, 20u16, Pane::Agents, false, "long"),
            (120u16, 40u16, Pane::Agents, false, "long"),
            (120u16, 40u16, Pane::Agents, true, "long"),
            (100u16, 10u16, Pane::NeedsYou, true, "closed"),
        ] {
            let lines: &[Vec<CellSeg>] = match peek {
                "long" => &long,
                "short" => &short,
                _ => &[],
            };
            let state = HomeState {
                focus,
                fold_ended: fold,
                view_width: width as usize,
                view_height: height as usize,
                ..HomeState::default()
            };
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                height,
                false,
                lines,
                "",
                true,
            );
            eprintln!("N {width}x{height} {focus:?} fold={fold} {peek}: flat={} needs={} agents={} limits={} peek={} rules={}{}{}{} titles=[{:?}][{:?}][{:?}][{:?}]",
                frame.flatten().len(),
                table_rows(&frame, TableTag::Needs).len(),
                table_rows(&frame, TableTag::Agents).len(),
                table_rows(&frame, TableTag::Limits).len(),
                table_rows(&frame, TableTag::Peek).len(),
                frame.needs_heavy as u8, frame.agents_heavy as u8, frame.limits_heavy as u8, frame.peek_heavy as u8,
                frame.needs_title, frame.agents_title, frame.limits_title, frame.peek_title);
        }
    }

    #[test]
    fn sized_layout_hands_unused_rows_down_to_the_pair() {
        // Unused rows hand down (Needs you to the pair to Limits)
        // and no blank row sits above the hint bar. At 80x24 the
        // pair shares one border row, every agent row fits and
        // Limits reads the leftover rows; at 60x20 the panes stack
        // and Limits keeps its title and one row.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        state.fold_ended = false;
        let frame = home_frame(
            &state,
            Some(&doc),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        assert!(
            frame.body.iter().any(|line| line.halves.len() == 2),
            "the pair shares one border row at 80x24"
        );
        let lines = frame.flatten();
        assert_eq!(
            lines.len(),
            24,
            "no blank row above the hint, got {lines:?}"
        );
        // Needs you keeps every head with its fixed detail line: the
        // focused table never scrolls at this size.
        let needs = frame.needs_block().join("\n");
        for item in needs_items(&doc) {
            let head = item.title.as_deref().unwrap_or("");
            assert!(
                needs.contains(head),
                "the needs-you row {head:?} stays drawn, got {needs:?}"
            );
        }
        assert!(
            needs.contains(words::DETAIL_WHY),
            "the fixed detail rides the focused table, got {needs:?}"
        );
        // Running now windows into the pair cap: every row is drawn
        // or named by a scroll count, so none is dropped silently.
        // Assert on Running now's own rows: the same ticket text
        // also appears in Needs you, so the joined screen cannot
        // prove every agent row is reachable.
        let agents_text = frame.agents_block().join("\n");
        for row in agent_rows(&doc, state.fold_ended) {
            let reference = ticket_ref(row);
            assert!(
                agents_text.contains(&reference) || names_hidden(&agents_text),
                "the row {reference:?} stays reachable, got {agents_text:?}"
            );
        }
        assert!(
            names_hidden(&agents_text),
            "the pair names its hidden agent rows, got {agents_text:?}"
        );
        assert_eq!(
            frame.limits_title,
            words::LIMITS_TITLE,
            "limits reads the leftover rows"
        );
        let limits_text = frame.limits_block().join("\n");
        assert!(
            !table_content_rows(&frame, TableTag::Limits).is_empty(),
            "limits shows rows at 80x24, got {limits_text:?}"
        );
        assert!(
            limits_text.contains("below") || limits_text.contains("above"),
            "limits names its hidden rows, got {limits_text:?}"
        );
        let small = home_frame(
            &state,
            Some(&doc),
            None,
            3,
            crate::render::Outage::Live { read_s: None },
            60,
            20,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(small.flatten().len(), 20, "no blank row at 60x20");
        assert_eq!(
            small.limits_title,
            words::LIMITS_TITLE,
            "limits keeps its chrome at 60x20"
        );
        let small_limits = small.limits_block().join("\n");
        assert!(
            small_limits.contains("below") || small_limits.contains("above"),
            "the collapsed Limits names its hidden rows, got {small_limits:?}"
        );
    }

    #[test]
    fn unfocused_compact_needs_shows_heads_only() {
        // When space is short an unfocused Needs-you pane compacts
        // to head lines: even the cursor item drops its why/do
        // lines while another pane holds focus.
        let doc = fixture_doc();
        let focused = HomeState::default();
        assert_eq!(focused.focus, Pane::NeedsYou);
        let full = home_needs_block(&focused, &doc, fixture_now(&doc), false, true).join("\n");
        assert!(full.contains(words::WHY_LABEL), "got {full:?}");
        let mut agents = HomeState::default();
        agents.focus = Pane::Agents;
        let shown = home_needs_block(&agents, &doc, fixture_now(&doc), false, true).join("\n");
        assert!(
            !shown.contains(words::WHY_LABEL),
            "heads only, got {shown:?}"
        );
        assert!(
            !shown.contains(words::DO_LABEL),
            "heads only, got {shown:?}"
        );
        assert!(shown.contains("Decision"), "heads stay, got {shown:?}");
    }

    #[test]
    fn narrow_terminals_stack_two_line_rows() {
        let doc = fixture_doc();
        let mut state = state_on_agents();
        let mut selected = None;
        let shown = home_lines(
            &state,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            50,
            20,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            shown.contains("  \u{2715} lost repo-a#41"),
            "the first row keeps its head line, got {shown:?}"
        );
        assert!(
            shown.contains("    worker 50m"),
            "role and run time ride the second line, got {shown:?}"
        );
        // The window never splits a row: moving the selection down
        // brings the next whole row into view.
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
        assert_eq!(selected.as_deref(), Some("agent-b2"));
        let scrolled = home_lines(
            &state,
            Some(&doc),
            selected.as_deref(),
            0,
            crate::render::Outage::Live { read_s: None },
            50,
            20,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(scrolled.contains("repo-b#7"), "got {scrolled:?}");
        assert!(
            scrolled.contains("    worker 20m"),
            "the selected row arrives whole, got {scrolled:?}"
        );
    }

    #[test]
    fn narrow_needs_rows_split_kind_ref_age_from_title() {
        // Ticket 1405: under 60 columns a Needs-you row is two
        // lines, the ref, kind and age on the first with the title
        // on the second.
        let doc = fixture_doc();
        let state = HomeState::default();
        let shown = home_lines(
            &state,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            50,
            20,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(
            shown.contains("repo-a#38"),
            "the first ref stays on screen, got {shown:?}"
        );
        let title_line = shown
            .lines()
            .find(|line| line.contains("Choose a cache layout"));
        assert!(
            title_line.is_some_and(|line| !line.contains("repo-a#38")),
            "the title rides its own second line, got {shown:?}"
        );
    }

    #[test]
    fn narrow_needs_rows_hold_the_stride_for_every_item() {
        // Every narrow row is exactly two lines, even a doctor row
        // whose title repeats its ref: the stride the narrow window
        // steps never parts a head from its title.
        let doc = fixture_doc();
        let now = fixture_now(&doc);
        for item in needs_items(&doc) {
            let lines = need_lines_narrow(item, now, false);
            assert_eq!(
                lines.len(),
                2,
                "two lines for {:?}, got {lines:?}",
                item.ref_
            );
        }
        let doctor = needs_items(&doc)
            .into_iter()
            .find(|item| item.kind.as_deref() == Some("doctor"))
            .expect("the fixture names a doctor item");
        let lines = need_lines_narrow(doctor, now, false);
        assert!(lines[0].contains("deps:example-tool"), "got {lines:?}");
        assert_eq!(lines[1], "    deps:example-tool", "got {lines:?}");
    }

    #[test]
    fn limits_overlay_opens_only_over_hidden_rows_and_scrolls_them() {
        // Ticket 1405: the Limits overlay opens from Tab only while
        // the pair actually hides Limits rows below the fold.
        // Running now stays drawn, the Limits side windows from the
        // first hidden row, j/k scrolls every hidden row into view,
        // and Esc dismisses the overlay in place.
        let doc = fixture_doc();
        let total = crate::limits::table_rows(&doc, false, false).len();
        assert!(total > 4, "the fixture hides Limits rows, got {total}");
        // At 80x21 the focused pair still hides Limits rows below
        // the fold; at 80x24 it shows every row, so the gate below
        // pins both sides.
        let mut state = HomeState {
            focus: Pane::Limits,
            view_width: 80,
            view_height: 21,
            ..HomeState::default()
        };
        let closed = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            21,
            false,
            &[],
            "",
            true,
        );
        // Padding halves carry no row: only halves with an
        // alphanumeric read as rows.
        let content_rows = |frame: &HomeFrame| -> Vec<String> {
            table_content_rows(frame, TableTag::Limits)
                .into_iter()
                .filter(|text| text.chars().any(|c| c.is_alphanumeric()))
                .collect()
        };
        let shown_closed = content_rows(&closed);
        assert!(
            !closed.agents_title.is_empty(),
            "Running now draws beside Limits"
        );
        assert!(
            !table_rows(&closed, TableTag::Agents).is_empty(),
            "Running now keeps its rows beside Limits"
        );
        assert!(
            shown_closed.len() < total,
            "the pair hides Limits rows below the fold, got {} of {total}",
            shown_closed.len(),
        );
        on_action(
            &mut state,
            &mut None,
            Some(&doc),
            Action::FocusNext,
            &[],
            true,
        );
        assert!(
            state.limits_overlay,
            "Tab on Limits opens the overlay, got focus {:?}",
            state.focus
        );
        assert_eq!(state.focus, Pane::Limits);
        let open = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            21,
            false,
            &[],
            "",
            true,
        );
        // Running now stays drawn with the same rows: the overlay
        // only re-windows the Limits side.
        assert!(
            !open.agents_title.is_empty(),
            "the overlay keeps Running now drawn"
        );
        assert_eq!(
            table_rows(&open, TableTag::Agents),
            table_rows(&closed, TableTag::Agents),
            "the overlay keeps the Running now rows",
        );
        // The open border names its scroll counts with the Esc hint
        // in one label: the whole `N more above  Esc close` text
        // fits the side with no ellipsis cut.
        let open_borders: Vec<String> = open
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| half.table == TableTag::Limits && half.role == LineRole::Border)
            .map(|half| half.text.clone())
            .collect();
        let open_border = open_borders.join("\n");
        assert!(
            open_border.contains("above") && open_border.contains("  Esc close"),
            "the overlay border keeps the whole scroll label, got {open_border:?}",
        );
        assert!(
            !open_border.contains('…'),
            "the overlay border never truncates its label, got {open_border:?}",
        );
        // The window opens on the first hidden row: every shown row
        // was hidden below the fold before.
        let shown_open = content_rows(&open);
        assert!(!shown_open.is_empty(), "the overlay shows the hidden rows");
        assert!(
            !shown_closed.contains(&shown_open[0]),
            "a previously hidden row becomes visible, got {:?}",
            shown_open[0],
        );
        // j/k scrolls every hidden row into view, down to the last
        // row and back to the first hidden one; the overlay never
        // scrolls past it back into the rows the closed pair shows.
        let mut seen: Vec<String> = shown_open.clone();
        for _ in 0..total {
            on_action(
                &mut state,
                &mut None,
                Some(&doc),
                Action::MoveDown,
                &[],
                true,
            );
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                21,
                false,
                &[],
                "",
                true,
            );
            seen.extend(content_rows(&frame));
        }
        for _ in 0..total {
            on_action(&mut state, &mut None, Some(&doc), Action::MoveUp, &[], true);
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                21,
                false,
                &[],
                "",
                true,
            );
            seen.extend(content_rows(&frame));
        }
        seen.sort();
        seen.dedup();
        assert!(
            seen.iter().all(|row| !shown_closed.contains(row)),
            "the overlay scrolls only hidden rows, got {seen:?}",
        );
        assert_eq!(
            seen.len(),
            total - shown_closed.len(),
            "j/k reaches every hidden row, got {seen:?}",
        );
        // The cursor clamps to the last live window start: past it
        // the view stops moving, so extra presses change neither the
        // cursor nor the view (no dead keys). G lands on the same
        // start, gg back on the first hidden row.
        for _ in 0..total {
            on_action(
                &mut state,
                &mut None,
                Some(&doc),
                Action::MoveDown,
                &[],
                true,
            );
        }
        let end_frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            21,
            false,
            &[],
            "",
            true,
        );
        let end_shown = content_rows(&end_frame);
        assert_eq!(
            state.limits_cursor + end_shown.len(),
            total,
            "the saturated cursor ends its window on the last row, got cursor {} with {end_shown:?}",
            state.limits_cursor,
        );
        let parked = state.limits_cursor;
        on_action(
            &mut state,
            &mut None,
            Some(&doc),
            Action::MoveDown,
            &[],
            true,
        );
        assert_eq!(
            state.limits_cursor, parked,
            "an extra j past the last window holds the cursor"
        );
        on_action(
            &mut state,
            &mut None,
            Some(&doc),
            Action::LastRow,
            &[],
            true,
        );
        assert_eq!(
            state.limits_cursor, parked,
            "G lands on the last live window start, got {}",
            state.limits_cursor,
        );
        on_action(
            &mut state,
            &mut None,
            Some(&doc),
            Action::FirstRow,
            &[],
            true,
        );
        assert_eq!(
            state.limits_cursor, state.limits_open_first,
            "gg returns to the first hidden row, got {}",
            state.limits_cursor,
        );
        // No hidden rows, no overlay: at 80x40 the pair shows every
        // Limits row, so Tab moves focus instead of opening.
        let mut tall = HomeState {
            focus: Pane::Limits,
            view_width: 80,
            view_height: 40,
            ..HomeState::default()
        };
        let tall_frame = home_frame(
            &tall,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            80,
            40,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            table_content_rows(&tall_frame, TableTag::Limits).len(),
            total,
            "at 80x40 the pair shows every Limits row"
        );
        on_action(
            &mut tall,
            &mut None,
            Some(&doc),
            Action::FocusNext,
            &[],
            true,
        );
        assert!(!tall.limits_overlay, "Tab moves on while no row hides");
        assert_eq!(tall.focus, Pane::NeedsYou);
        // Below the side-by-side tier Tab never opens the overlay.
        let mut narrow = HomeState {
            focus: Pane::Limits,
            view_width: 60,
            view_height: 20,
            ..HomeState::default()
        };
        on_action(
            &mut narrow,
            &mut None,
            Some(&doc),
            Action::FocusNext,
            &[],
            true,
        );
        assert!(
            !narrow.limits_overlay,
            "no overlay below the side-by-side tier"
        );
        // The open overlay fits every height it can draw at, and
        // Esc dismisses it in place.
        for height in [12u16, 13, 21, 24] {
            let open = HomeState {
                focus: Pane::Limits,
                view_width: 80,
                view_height: height as usize,
                limits_overlay: true,
                ..HomeState::default()
            };
            let sized = home_frame(
                &open,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                height,
                false,
                &[],
                "",
                true,
            );
            assert!(
                sized.flatten().len() <= height as usize,
                "{height}: the open overlay fits, got {}",
                sized.flatten().len()
            );
            assert!(
                !sized.limits_title.is_empty(),
                "{height}: the overlay keeps its title"
            );
        }
        on_action(&mut state, &mut None, Some(&doc), Action::Close, &[], true);
        assert!(
            !state.limits_overlay,
            "Esc dismisses the overlay, got {}",
            state.limits_overlay
        );
        assert_eq!(state.focus, Pane::Limits);
    }

    #[test]
    fn overlay_width_follows_the_pair_floor_and_the_wide_rule() {
        // Ticket 2139: the overlay tier is the pair floor below the
        // wide width, derived from the one 120-column fact instead
        // of re-spelled bounds: 79 stacks, 80 to 119 overlay, 120
        // and up go wide.
        assert!(!overlay_width(79));
        assert!(overlay_width(80));
        assert!(overlay_width(119));
        assert!(!overlay_width(120));
        for width in 0..=200 {
            assert_eq!(
                overlay_width(width),
                width >= 80 && !crate::ledger::wide_columns(width),
                "the overlay tier drifts from its resolvers at {width}",
            );
        }
    }

    #[test]
    fn stacked_and_narrow_limits_scroll_reaches_every_row() {
        // Below 80 columns the focused Limits pane windows from its
        // cursor: j/k reaches every row at 60x20 and 70x24 (stacked)
        // and at 50x16 (narrow, where the focused pane keeps its
        // one-row floor), while Running now stays drawn and the
        // other panes hold still.
        let doc = fixture_doc();
        let total = crate::limits::table_rows(&doc, false, false).len();
        assert!(total > 4, "the fixture hides Limits rows, got {total}");
        for (width, height) in [(60u16, 20u16), (70, 24), (50, 16)] {
            let tag = format!("{width}x{height}");
            // The fitted rows the frame windows, refitted here so
            // the test pins the wiring (which cursor the frame
            // passes), never the fitting itself.
            let spec_l = crate::ledger::limits_spec(width as usize, false);
            let fitted: Vec<String> = crate::limits::table_rows(&doc, false, false)
                .iter()
                .map(|row| fit_limit_row(row, &spec_l, false, width as usize, false).text)
                .collect();
            assert_eq!(fitted.len(), total, "{tag}: the rows refit one to one");
            let mut state = HomeState {
                focus: Pane::Limits,
                view_width: width as usize,
                view_height: height as usize,
                ..HomeState::default()
            };
            let render = |state: &HomeState| {
                home_frame(
                    state,
                    Some(&doc),
                    Some("agent-b2"),
                    3,
                    crate::render::Outage::Live { read_s: None },
                    width,
                    height,
                    false,
                    &[],
                    "",
                    true,
                )
            };
            let first = render(&state);
            // The unfocused panes collapse where the focused pane
            // needs the rows (Running now is already gone at 60x20
            // and 50x16): the one focus rule holds everywhere, and
            // whatever Running now shows stays put while Limits
            // scrolls.
            assert_eq!(
                usize::from(first.needs_heavy)
                    + usize::from(first.agents_heavy)
                    + usize::from(first.limits_heavy),
                1,
                "{tag}: one focus rule"
            );
            assert!(
                !first.limits_title.is_empty() && first.limits_heavy,
                "{tag}: the focused Limits pane holds focus"
            );
            assert!(
                !table_rows(&first, TableTag::Limits).is_empty(),
                "{tag}: a focused Limits pane draws at least one row"
            );
            let agents_rows = table_rows(&first, TableTag::Agents);
            // j/k walks the cursor end to end: every fitted row
            // appears, the cursor parks on the last row, and an
            // extra press holds still.
            let mut seen: Vec<String> = table_rows(&first, TableTag::Limits);
            for _ in 0..total {
                on_action(
                    &mut state,
                    &mut None,
                    Some(&doc),
                    Action::MoveDown,
                    &[],
                    true,
                );
                let frame = render(&state);
                assert_eq!(
                    table_rows(&frame, TableTag::Agents),
                    agents_rows,
                    "{tag}: scrolling Limits holds Running now still"
                );
                assert_eq!(
                    state.need_cursor, 0,
                    "{tag}: scrolling Limits holds Needs you still"
                );
                seen.extend(table_rows(&frame, TableTag::Limits));
            }
            for row in &fitted {
                assert!(
                    seen.contains(row),
                    "{tag}: j/k reaches every Limits row, missing {row:?} in {seen:?}"
                );
            }
            assert_eq!(
                state.limits_cursor,
                total - 1,
                "{tag}: j parks the cursor on the last row"
            );
            let parked = state.limits_cursor;
            on_action(
                &mut state,
                &mut None,
                Some(&doc),
                Action::MoveDown,
                &[],
                true,
            );
            assert_eq!(
                state.limits_cursor, parked,
                "{tag}: an extra j past the last row holds still"
            );
            // k walks back to the opening window.
            for _ in 0..total {
                on_action(&mut state, &mut None, Some(&doc), Action::MoveUp, &[], true);
            }
            assert_eq!(state.limits_cursor, 0, "{tag}: k returns to the first row");
            assert_eq!(
                table_rows(&render(&state), TableTag::Limits),
                table_rows(&first, TableTag::Limits),
                "{tag}: the opening window returns"
            );
        }
    }

    #[test]
    fn narrow_sweep_holds_one_focus_drawn_poll_and_visible_selection() {
        // Ticket 1405: over heights 12 to 21 at widths 40, 60, 80,
        // 100 and 120, exactly one focus rule shows, a drawn pane
        // polls while an undrawn one does not, and the selection
        // stays visible.
        use crate::app::App;
        let doc = fixture_doc();
        let ids = visible_ids(&doc, false);
        let selected = ids.first().map(String::as_str);
        let need_last = needs_items(&doc).len().saturating_sub(1);
        let lim_last = crate::limits::table_rows(&doc, false, false)
            .len()
            .saturating_sub(1);
        for width in [40u16, 60, 80, 100, 120] {
            for height in 12u16..=21 {
                for focus in [Pane::NeedsYou, Pane::Agents, Pane::Limits] {
                    // The sweep parks the cursors at the top and at the
                    // last item: the windowed panes must hold the cursor
                    // row at both ends, never only at the default top.
                    for parked_end in [false, true] {
                        let state = HomeState {
                            focus,
                            // The unfolded fold state matches the `ids`
                            // the selection asserts against, so the
                            // selected agent resolves in the frame.
                            fold_ended: false,
                            need_cursor: if parked_end { need_last } else { 0 },
                            limits_cursor: if parked_end { lim_last } else { 0 },
                            ..HomeState::default()
                        };
                        let frame = home_frame(
                            &state,
                            Some(&doc),
                            selected,
                            3,
                            crate::render::Outage::Live { read_s: None },
                            width,
                            height,
                            false,
                            &[],
                            "",
                            true,
                        );
                        let tag = if parked_end {
                            format!("{width}x{height} {focus:?} end")
                        } else {
                            format!("{width}x{height} {focus:?} top")
                        };
                        let rules = usize::from(frame.needs_heavy)
                            + usize::from(frame.agents_heavy)
                            + usize::from(frame.limits_heavy)
                            + usize::from(frame.peek_heavy);
                        assert_eq!(rules, 1, "{tag}: one focus rule");
                        if width < 120 {
                            assert!(
                                frame.peek_title.is_empty(),
                                "{tag}: no peek drawn below 120 columns"
                            );
                        }
                        // The poll half of the sweep: with the peek pane
                        // open it polls exactly where the width draws it
                        // (120 columns), and draws no poll where no pane
                        // draws; closed it makes zero calls everywhere.
                        let mut app = App::default();
                        app.snapshot = Some(doc.clone());
                        app.selected = Some("agent-b2".to_string());
                        app.home.focus = focus;
                        app.home.view_width = width as usize;
                        app.home.view_height = height as usize;
                        app.peek.open = true;
                        if crate::ledger::peek_draws(width as usize) {
                            assert!(
                                crate::peek::ask_for(&app).is_some(),
                                "{tag}: the drawn pane polls"
                            );
                        } else {
                            assert!(
                                crate::peek::ask_for(&app).is_none(),
                                "{tag}: no poll where no pane draws"
                            );
                        }
                        app.peek.open = false;
                        assert!(
                            crate::peek::ask_for(&app).is_none(),
                            "{tag}: the closed pane makes zero calls"
                        );
                        // The selection half of the sweep: the focused
                        // pane's cursor row is drawn, with no
                        // hidden-count escape. The one-focus rule above
                        // already pins that the focused pane draws, so a
                        // hidden cursor row fails here, never skips.
                        match focus {
                            Pane::NeedsYou => {
                                let items = needs_items(&doc);
                                let reference = crate::render::clean(
                                    items[state.need_cursor].ref_.as_deref().unwrap_or(""),
                                );
                                assert!(
                                    !reference.is_empty(),
                                    "{tag}: the fixture names a ref for the cursor item"
                                );
                                let flat = table_rows(&frame, TableTag::Needs).join("\n");
                                assert!(
                                    flat.contains(&reference as &str),
                                    "{tag}: the Needs-you cursor item stays visible"
                                );
                                let sel = table_selected(&frame, TableTag::Needs).join("\n");
                                assert!(
                                    sel.contains(&reference as &str),
                                    "{tag}: the Needs-you cursor keeps the reverse bar"
                                );
                            }
                            Pane::Agents => {
                                let id = selected.expect("the fixture selects an agent");
                                let needle = crate::peek::row_for_id(Some(&doc), id)
                                    .and_then(|row| row.number)
                                    .map(|n| format!("#{n}"))
                                    .expect("the fixture ids carry numbers");
                                let flat = table_rows(&frame, TableTag::Agents).join("\n");
                                assert!(
                                    flat.contains(&needle),
                                    "{tag}: the selected row stays visible"
                                );
                                let sel = table_selected(&frame, TableTag::Agents).join("\n");
                                assert!(
                                    sel.contains(&needle),
                                    "{tag}: the selected row keeps the reverse bar"
                                );
                            }
                            Pane::Limits => {
                                let rows = table_rows(&frame, TableTag::Limits);
                                assert!(
                                    !rows.is_empty(),
                                    "{tag}: the Limits window holds its cursor row"
                                );
                                // The closed pair at 80 and up windows from
                                // the top, never from the cursor: a parked
                                // end cursor stays hidden until Tab opens
                                // the overlay (the hint bar notes the park
                                // as harmless), so only the stacked and
                                // narrow tiers must hold the cursor row.
                                if parked_end && width >= 80 {
                                    continue;
                                }
                                // The fitted rows the frame windows,
                                // refitted here so the sweep pins the
                                // wiring (the window holds the cursor),
                                // never the fitting itself. The pair
                                // tier drops the right half's edge
                                // column, so both shapes read.
                                let wide = crate::ledger::wide_columns(width as usize);
                                let outer = if width < 60 {
                                    width as usize
                                } else if width >= 80 {
                                    width as usize - (width as usize * 11) / 20 + 1
                                } else {
                                    width as usize
                                };
                                let spec_l = crate::ledger::limits_spec(outer, wide);
                                let fitted: Vec<String> =
                                    crate::limits::table_rows(&doc, false, wide)
                                        .iter()
                                        .map(|row| {
                                            fit_limit_row(row, &spec_l, wide, outer, false).text
                                        })
                                        .collect();
                                let want = &fitted[state.limits_cursor];
                                let trimmed: String = want.chars().skip(1).collect();
                                assert!(
                                    rows.iter().any(|text| text == want || text == &trimmed),
                                    "{tag}: the Limits window holds its cursor row, got {rows:?}"
                                );
                            }
                            Pane::Peek => {}
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn under_40x12_names_the_real_size() {
        let doc = fixture_doc();
        let shown = home_lines(
            &HomeState::default(),
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            39,
            12,
            false,
            &[],
            "",
            true,
        );
        assert_eq!(
            shown,
            vec!["terminal too small: needs 40x12, has 39x12".to_string()]
        );
    }

    #[test]
    fn names_hidden_spots_every_hidden_marker() {
        // Both hidden-rows wordings count: the directional scroll
        // counts and the `+N more` marker, which ends the line with
        // no trailing space on a narrow title. Ordinary words
        // containing the marker syllables never count.
        assert!(names_hidden("Needs you +12 more"));
        assert!(names_hidden("1 more below"));
        assert!(names_hidden("2 more above"));
        assert!(names_hidden("1 above, 3 below"));
        assert!(!names_hidden("Needs you"));
        assert!(!names_hidden(""));
        assert!(!names_hidden("Ask for more context"));
        assert!(!names_hidden("Read more about it"));
        assert!(!names_hidden("moreover"));
        assert!(!names_hidden("see above"));
        assert!(!names_hidden("1 more"));
        assert!(!names_hidden("+ more"));
        assert!(!names_hidden("3 below zero"));
        assert!(!names_hidden("level 5 above"));
        assert!(!names_hidden("+2 morex"));
        assert!(!names_hidden("1 more belowx"));
    }

    #[test]
    fn narrow_tables_name_their_hidden_rows() {
        // Below 60 columns the Needs-you and Running-now panes are
        // unboxed: a windowed list names its hidden rows in its title,
        // so no row is ever dropped silently on the narrow path.
        let doc = long_doc(30, 25);
        let mut state = HomeState::default();
        state.focus = Pane::NeedsYou;
        let frame = home_frame(
            &state,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            50,
            14,
            false,
            &[],
            "",
            true,
        );
        assert!(
            !frame.needs_title.is_empty(),
            "the focused narrow list stays drawn"
        );
        assert!(
            names_hidden(&frame.needs_title),
            "the windowed narrow Needs-you names its hidden rows, got {:?}",
            frame.needs_title
        );
    }

    /// The narrow hidden-count exactness sweep over one snapshot,
    /// shared by the single- and multi-ended pins below. The fold
    /// stays exactly one line no matter how many ended rows it
    /// hides, so above/below count whole line-pairs only and
    /// `hidden_ended` counts the ended rows beside them.
    fn assert_narrow_marker_exact(doc: &Snapshot) {
        let ended = ended_count(doc);
        assert!(ended >= 1, "the probe hides at least one ended row");
        let mut state = state_on_agents();
        state.fold_ended = true;
        let (rows, _) = agents_body(&state, doc, Some("agent-a9"), fixture_now(doc), false, true);
        let (title, rows, _) = split_title(rows, None);
        assert!(
            title.starts_with(words::AGENTS_TITLE),
            "split strips the title only, got {title:?}"
        );
        let fold_line = words::ended_line(ended);
        assert_eq!(
            rows.last().map(|(line, _)| line.as_str()),
            Some(fold_line.as_str()),
            "the fold line rides the windowed rows"
        );
        let visible = agent_rows(doc, true).len();
        // Every cap from starved to ample, cursor parked or on any
        // agent row: the marker always reads the true total.
        let cursors: Vec<Option<usize>> = std::iter::once(None)
            .chain((0..visible).map(|k| Some(2 * k)))
            .collect();
        for cap in 0..=rows.len() + 2 {
            for cursor in cursors.iter().copied() {
                let (shown, above, below) = window_capped(&rows, cursor, cap, 2);
                let fold_shown = usize::from(shown.iter().any(|(line, _)| line == &fold_line));
                assert_eq!(
                    (shown.len() - fold_shown) % 2,
                    0,
                    "ended={ended}: pairs never split (cap {cap}, cursor {cursor:?})"
                );
                let shown_pairs = (shown.len() - fold_shown) / 2;
                assert_eq!(
                    above + below + ended,
                    visible - shown_pairs + ended,
                    "ended={ended}: marker exact (cap {cap}, cursor {cursor:?})"
                );
            }
        }
    }

    #[test]
    fn narrow_running_title_counts_the_fold_line_once() {
        // Ticket 1698: narrow, folded, selection near the top with a
        // starved cap that cuts the trailing fold line. The title
        // marker must read the true hidden-row total, not one
        // higher: the window counts whole line-pairs, so the single
        // fold line never inflates above/below, and hidden_ended
        // counts the ended rows beside them.
        let doc = fixture_doc();
        assert_eq!(ended_count(&doc), 1, "fixture carries one ended row");
        assert_narrow_marker_exact(&doc);
    }

    #[test]
    fn narrow_running_title_stays_exact_with_several_ended_rows() {
        // Ticket 1898 (review low on #1698): the hidden count keys
        // on ended rows and two or more can exist, so the same sweep
        // runs with three. The fold stays one line however many rows
        // it hides, so the marker reads the true total here too.
        let mut doc = fixture_doc();
        if let Some(Section::Data(rows)) = doc.agents.as_mut() {
            for (n, id) in ["agent-e1", "agent-e2"].iter().enumerate() {
                rows.push(AgentRow {
                    id: Some(id.to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(40 + n as u64),
                    status: Some("ended".to_string()),
                    ..Default::default()
                });
            }
        }
        assert_eq!(ended_count(&doc), 3, "the probe hides three ended rows");
        assert_narrow_marker_exact(&doc);
    }

    #[test]
    fn narrow_running_frame_names_the_true_hidden_total() {
        // Ticket 1698 end to end: narrow folded frames name every
        // hidden row in the Running-now title, and the count always
        // matches the rows the frame actually drew.
        let doc = fixture_doc();
        let ended = ended_count(&doc);
        assert_eq!(ended, 1, "fixture carries one ended row");
        let visible = agent_rows(&doc, true).len();
        let fold_line = words::ended_line(ended);
        for height in [12u16, 13, 14, 15, 16, 18, 20] {
            let mut state = state_on_agents();
            state.fold_ended = true;
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-a9"),
                0,
                crate::render::Outage::Live { read_s: None },
                50,
                height,
                false,
                &[],
                "",
                true,
            );
            if frame.agents_title.is_empty() {
                continue;
            }
            let drawn = table_content_rows(&frame, TableTag::Agents);
            let fold_drawn = drawn.iter().filter(|line| *line == &fold_line).count();
            assert_eq!(
                (drawn.len() - fold_drawn) % 2,
                0,
                "height {height}: pairs never split, drew {drawn:?}"
            );
            let hidden = visible - (drawn.len() - fold_drawn) / 2 + ended;
            if hidden == 0 {
                assert!(
                    !frame.agents_title.contains('+'),
                    "height {height}: a fitting list keeps a plain title, got {:?}",
                    frame.agents_title
                );
            } else {
                let marker = words::more_hidden(hidden);
                assert!(
                    frame.agents_title.contains(&marker),
                    "height {height}: title {:?} names {marker:?}, drew {drawn:?}",
                    frame.agents_title
                );
            }
        }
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
        let shown = home_needs_block(&HomeState::default(), &doc, None, false, false).join("\n");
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
        let shown = home_needs_block(&HomeState::default(), &doc, fixture_now(&doc), false, false)
            .join("\n");
        assert!(shown.contains("Nothing needs you."), "got {shown:?}");
        assert!(
            shown.contains("(2 running, 1 waiting, 1 held)"),
            "the rest of the sentence stays, got {shown:?}"
        );
    }

    #[test]
    fn control_bytes_never_reach_a_home_line() {
        // Every external string on the path is cleaned: the `why`
        // detail, the verdict sentence, its empty-list rest, an
        // unknown status word and an unknown kind.
        let mut doc = fixture_doc();
        if let Some(Section::Data(needs)) = doc.needs_you.as_mut() {
            needs.verdict.sentence = Some("7 things need you\x1b (2 running).".to_string());
            if let Some(first) = needs.items.first_mut() {
                first.why = Some("pick\x1boption\x07".to_string());
                first.kind = Some("weird-\x07kind".to_string());
            }
        }
        if let Some(Section::Data(rows)) = doc.agents.as_mut() {
            if let Some(first) = rows.first_mut() {
                first.status = Some("restless\x1b".to_string());
            }
        }
        let shown = home_lines(
            &HomeState::default(),
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        assert!(shown.contains("pickoption"), "got {shown:?}");
        assert!(
            shown.contains("7 things need you (2 running)."),
            "got {shown:?}"
        );
        assert!(
            shown.contains("restless"),
            "the unknown status word keeps its text, got {shown:?}"
        );
        assert!(
            shown.contains("weird-kind"),
            "the unknown kind keeps its text, got {shown:?}"
        );
        assert!(
            shown.chars().all(|c| !c.is_control() || c == '\n'),
            "no control byte reaches a Home line, got {shown:?}"
        );
        // The empty-list rest is cleaned too: an escape in the
        // verdict tail never reaches the calm line.
        let mut calm = fixture_doc();
        if let Some(Section::Data(needs)) = calm.needs_you.as_mut() {
            needs.items.clear();
            needs.verdict.sentence = Some("Nothing needs you. (\x1b2 running)".to_string());
        }
        let calm = home_needs_block(
            &HomeState::default(),
            &calm,
            fixture_now(&calm),
            false,
            false,
        )
        .join("\n");
        assert!(calm.contains("(2 running)"), "got {calm:?}");
        assert!(
            calm.chars().all(|c| !c.is_control() || c == '\n'),
            "got {calm:?}"
        );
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
        let shown = home_lines(
            &HomeState::default(),
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        )
        .join("\n");
        for banned in words::BANNED {
            assert!(
                !shown.contains(banned),
                "{shown:?} carries banned {banned:?}"
            );
        }
    }

    #[test]
    fn a_long_peek_leaves_every_list_row_reachable() {
        // The lists size first: with a short or a 40-line peek
        // open, and with the pane closed, every Needs-you head and
        // every Running-now row stays reachable at 80x24 and 120x40,
        // folded or not: drawn, or named by a scroll count so none
        // is dropped silently. The Running-now block is searched on
        // its own: the same ticket text also appears in Needs you,
        // so the joined screen cannot prove every agent row fits.
        // The peek takes only what is left.
        let doc = fixture_doc();
        let mut long = vec![prow("Peek: repo-b#7 worker running (following)")];
        long.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let mut short = vec![prow("Peek: repo-b#7 worker running (following)")];
        short.extend((0..3).map(|n| prow(&format!("19:40:0{n} tail line {n}"))));
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            for fold in [false, true] {
                for (kind, peek) in [("short", &short), ("long", &long)] {
                    for open in [true, false] {
                        let state = HomeState {
                            focus: Pane::Agents,
                            fold_ended: fold,
                            ..HomeState::default()
                        };
                        let lines: &[Vec<CellSeg>] = if open { peek } else { &[] };
                        let frame = home_frame(
                            &state,
                            Some(&doc),
                            Some("agent-b2"),
                            3,
                            crate::render::Outage::Live { read_s: None },
                            width,
                            height,
                            false,
                            lines,
                            "",
                            true,
                        );
                        let tag = format!("{width}x{height} fold={fold} {kind} open={open}");
                        let needs = frame.needs_block().join("\n");
                        for item in needs_items(&doc) {
                            let head = item.title.as_deref().unwrap_or("");
                            assert!(
                                needs.contains(head) || names_hidden(&needs),
                                "{tag}: the needs-you row {head:?} stays reachable, got {needs:?}"
                            );
                        }
                        let agents = frame.agents_block().join("\n");
                        for row in agent_rows(&doc, fold) {
                            let reference = ticket_ref(row);
                            assert!(
                                agents.contains(&reference) || names_hidden(&agents),
                                "{tag}: the running-now row {reference:?} stays reachable, got {agents:?}"
                            );
                        }
                        if fold {
                            assert!(
                                agents.contains("1 ended"),
                                "{tag}: the folded ended line stays drawn, got {agents:?}"
                            );
                        }
                        // Exactly one focus rule rides on the focused
                        // list pane while the peek stays open beside it.
                        let rules = usize::from(frame.needs_heavy)
                            + usize::from(frame.agents_heavy)
                            + usize::from(frame.peek_heavy);
                        assert_eq!(rules, 1, "{tag}: one focus rule only");
                    }
                }
            }
        }
    }

    #[test]
    fn overflow_sizes_window_to_minimums_with_labels() {
        // At 60x20 the stacked tables window to their minimums: the
        // focused Running now keeps its selected row, Needs you its
        // heads, Limits its chrome, each with the scroll counts
        // naming the rows it could not show. Peek draws at 120
        // columns and up, so below that the open and closed panes
        // read the same and exactly one focus rule shows. Folded,
        // the ended count folds into the pair border; unfolded, the
        // live rows scroll under the cursor instead.
        let doc = fixture_doc();
        let mut long = vec![prow("Peek: repo-b#7 worker running (following)")];
        long.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let mut short = vec![prow("Peek: repo-b#7 worker running (following)")];
        short.extend((0..3).map(|n| prow(&format!("19:40:0{n} tail line {n}"))));
        for fold in [false, true] {
            for (kind, peek) in [("short", &short), ("long", &long)] {
                let state = HomeState {
                    focus: Pane::Agents,
                    fold_ended: fold,
                    ..HomeState::default()
                };
                let frame = home_frame(
                    &state,
                    Some(&doc),
                    Some("agent-b2"),
                    3,
                    crate::render::Outage::Live { read_s: None },
                    60,
                    20,
                    false,
                    peek,
                    "",
                    true,
                );
                let tag = format!("60x20 fold={fold} {kind} open");
                assert_eq!(
                    frame.flatten().len(),
                    20,
                    "{tag}: no blank row and no overflow"
                );
                let needs = frame.needs_block().join("\n");
                for item in needs_items(&doc) {
                    let head = item.title.as_deref().unwrap_or("");
                    assert!(
                        needs.contains(head) || names_hidden(&needs),
                        "{tag}: the needs-you row {head:?} stays reachable, got {needs:?}"
                    );
                }
                assert!(
                    names_hidden(&needs),
                    "{tag}: Needs you names its hidden rows, got {needs:?}"
                );
                let agents = frame.agents_block().join("\n");
                assert!(
                    agents.contains("repo-b#7"),
                    "{tag}: the selected row stays drawn, got {agents:?}"
                );
                assert!(
                    names_hidden(&agents),
                    "{tag}: Running now names its hidden rows, got {agents:?}"
                );
                if fold {
                    assert!(
                        agents.contains("1 ended"),
                        "{tag}: the folded ended count stays, got {agents:?}"
                    );
                }
                for row in agent_rows(&doc, fold) {
                    let reference = ticket_ref(row);
                    assert!(
                        agents.contains(&reference) || names_hidden(&agents),
                        "{tag}: the running-now row {reference:?} stays reachable, got {agents:?}"
                    );
                }
                // Below 120 columns the peek pane is not drawn and
                // draws no rows: open and closed read the same lists.
                assert!(
                    frame.peek_title.is_empty() && table_rows(&frame, TableTag::Peek).is_empty(),
                    "{tag}: no peek below 120 columns, got {:?}",
                    frame.peek_title
                );
                let limits = frame.limits_block().join("\n");
                assert!(
                    !frame.limits_title.is_empty(),
                    "{tag}: Limits keeps its chrome"
                );
                assert!(
                    limits.contains("below") || limits.contains("above"),
                    "{tag}: the collapsed Limits names its hidden rows, got {limits:?}"
                );
                let rules = usize::from(frame.needs_heavy)
                    + usize::from(frame.agents_heavy)
                    + usize::from(frame.peek_heavy);
                assert_eq!(rules, 1, "{tag}: one focus rule only");
            }
        }
    }

    #[test]
    fn hidden_rows_read_as_plus_n_more_at_60x20_with_a_long_peek() {
        // Ticket 1340: at 60x20 with a long peek open and the ended
        // rows folded, both T2 lists window and name every hidden row
        // in one `+N more` footer marker. Running now counts the
        // folded-ended row too, so the folded line reads as hidden
        // beside the fold label that names its unfold key.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-b#7 worker running (following)")];
        peek.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let state = HomeState {
            focus: Pane::Agents,
            ..HomeState::default()
        };
        assert!(state.fold_ended, "the binary starts folded");
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            60,
            20,
            false,
            &peek,
            "",
            true,
        );
        assert_eq!(frame.flatten().len(), 20, "no blank row and no overflow");
        let needs = frame.needs_block().join("\n");
        assert!(
            needs.contains(&words::more_hidden(5)),
            "Needs you names its five hidden rows, got {needs:?}"
        );
        let agents = frame.agents_block().join("\n");
        assert!(
            agents.contains(&words::more_hidden(4)),
            "Running now names its windowed rows plus the folded one, got {agents:?}"
        );
        assert!(
            agents.contains("1 ended"),
            "the fold label keeps the unfold key, got {agents:?}"
        );
    }

    #[test]
    fn tab_walks_every_drawn_pane_and_skips_only_the_undrawn_peek() {
        // At 60x20 with a 40-line peek open the stacked Limits
        // collapses to its chrome with a scroll count, then expands
        // again the moment Tab parks on it; Tab walks Needs you,
        // Running now and Limits, skipping only the peek pane the
        // width never draws. Exactly one focus rule rides the screen
        // after every key.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-b#7 worker running (following)")];
        peek.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let mut state = HomeState {
            focus: Pane::Agents,
            view_width: 60,
            view_height: 20,
            ..HomeState::default()
        };
        let frame = home_frame(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            crate::render::Outage::Live { read_s: None },
            60,
            20,
            false,
            &peek,
            "",
            true,
        );
        assert!(
            table_content_rows(&frame, TableTag::Limits).is_empty(),
            "the starved Limits keeps its chrome only, got {:?}",
            table_rows(&frame, TableTag::Limits)
        );
        let mut selected = Some("agent-b2".to_string());
        // Exactly one focus rule rides the screen after every key.
        let one_rule = |state: &HomeState| {
            let frame = home_frame(
                state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                60,
                20,
                false,
                &peek,
                "",
                true,
            );
            let rules = usize::from(frame.needs_heavy)
                + usize::from(frame.agents_heavy)
                + usize::from(frame.limits_heavy)
                + usize::from(frame.peek_heavy);
            assert_eq!(rules, 1, "one focus rule only, got {:?}", state.focus);
        };
        one_rule(&state);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek,
            true,
        );
        assert_eq!(
            state.focus,
            Pane::Limits,
            "Tab parks on Limits and it expands to its rows"
        );
        one_rule(&state);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek,
            true,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        one_rule(&state);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek,
            true,
        );
        assert_eq!(state.focus, Pane::Agents);
        one_rule(&state);
    }

    #[test]
    fn a_long_peek_at_60x20_keeps_minimums_and_one_rule() {
        // At 60x20 the stacked tables window to their minimums while
        // the collapsed Limits names its hidden rows. Peek draws at
        // 120 columns and up, so at 60 wide the open and closed panes
        // read the same lists: every drawn pane keeps at least its
        // title and a row, and exactly one focus rule shows.
        let doc = fixture_doc();
        let mut peek = vec![prow("Peek: repo-b#7 worker running (following)")];
        peek.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        for open in [true, false] {
            let state = HomeState {
                focus: Pane::Agents,
                fold_ended: false,
                ..HomeState::default()
            };
            let lines: &[Vec<CellSeg>] = if open { &peek } else { &[] };
            let frame = home_frame(
                &state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                60,
                20,
                false,
                lines,
                "",
                true,
            );
            assert_eq!(
                frame.flatten().len(),
                20,
                "open={open}: no blank row and no overflow"
            );
            assert!(
                !frame.needs_title.is_empty()
                    && !table_content_rows(&frame, TableTag::Needs).is_empty(),
                "open={open}: Needs you keeps its title and a row"
            );
            assert!(
                !frame.agents_title.is_empty()
                    && !table_content_rows(&frame, TableTag::Agents).is_empty(),
                "open={open}: Running now keeps its title and a row"
            );
            // Below 120 columns the peek pane is not drawn and draws
            // no rows: open and closed read the same lists.
            assert!(
                frame.peek_title.is_empty() && table_rows(&frame, TableTag::Peek).is_empty(),
                "open={open}: no peek below 120 columns, got {:?}",
                frame.peek_title
            );
            let limits = frame.limits_block().join("\n");
            assert!(
                limits.contains("below") || limits.contains("above"),
                "open={open}: the collapsed Limits names its hidden rows, got {limits:?}"
            );
            let rules = usize::from(frame.needs_heavy)
                + usize::from(frame.agents_heavy)
                + usize::from(frame.peek_heavy);
            assert_eq!(rules, 1, "open={open}: one focus rule only");
        }
    }

    #[test]
    fn exact_fit_heights_keep_the_focused_peek_drawn_and_polled() {
        // At exact-fit heights the lists' natural height equals the
        // body, which once sized the open peek to zero rows while it
        // still polled. The frame now reserves the title, the focus
        // rule and one body line, falling through to the scrolling
        // minimums when the lists leave less than that.
        use crate::app::App;
        use crate::model::{PeekDoc, PeekLine};
        fn open_app() -> App {
            let mut app = App::default();
            app.snapshot = Some(fixture_doc());
            app.footer = Some(crate::app::Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.selected = Some("agent-b2".to_string());
            app.peek.open = true;
            app.home = HomeState {
                focus: Pane::Peek,
                ..HomeState::default()
            };
            app.peek.shown = Some(crate::peek::PeekTarget {
                id: String::new(),
                repo: "repo-b".to_string(),
                number: 7,
                role: Some("worker".to_string()),
            });
            app.peek.doc = Some(PeekDoc {
                state: "ready".to_string(),
                lines: (0..3)
                    .map(|n| PeekLine {
                        at: format!("19:40:0{n}"),
                        kind: String::new(),
                        text: format!("tail line {n}"),
                        head: false,
                    })
                    .collect(),
                truncated: false,
            });
            app
        }
        // The small heights overflow the lists, so the wide sizes
        // only sweep the lower half where the overflow branch runs.
        let sizes: Vec<(u16, u16)> = [60u16, 80]
            .into_iter()
            .flat_map(|width| (12u16..=21).map(move |height| (width, height)))
            .chain(
                [100u16, 120]
                    .into_iter()
                    .flat_map(|width| (12u16..=16).map(move |height| (width, height))),
            )
            .collect();
        for (width, height) in sizes {
            // Open, focus on the pane and on a list: exactly one
            // focus rule, a title and at least one body line, and
            // the worker still polls while the pane is drawn. Peek
            // focus only parks where the pane draws (120 columns
            // and up); below that Tab and `p` never leave it there.
            let foci: &[Pane] = if width >= 120 {
                &[Pane::Peek, Pane::Agents]
            } else {
                &[Pane::Agents]
            };
            for focus in foci {
                let mut app = open_app();
                app.home.focus = *focus;
                app.home.view_width = width as usize;
                app.home.view_height = height as usize;
                let peek = crate::peek::render_full_rows(
                    &app.peek,
                    app.snapshot.as_ref(),
                    width as usize,
                    false,
                );
                let frame = home_frame(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    3,
                    crate::render::Outage::Live { read_s: None },
                    width,
                    height,
                    false,
                    &peek,
                    "",
                    true,
                );
                let rules = usize::from(frame.needs_heavy)
                    + usize::from(frame.agents_heavy)
                    + usize::from(frame.peek_heavy);
                assert_eq!(rules, 1, "{width}x{height} {focus:?}: one focus rule only");
                if crate::ledger::peek_draws(width as usize) {
                    // The open pane polls wherever the width draws
                    // it. Parked on the pane it keeps its title and a
                    // line at every swept height; under another focus
                    // the lists size first and the pane keeps whatever
                    // rows the body affords.
                    assert!(
                        crate::peek::ask_for(&app).is_some(),
                        "{width}x{height} {focus:?}: the open pane polls"
                    );
                    if *focus == Pane::Peek {
                        assert!(
                            !frame.peek_title.is_empty(),
                            "{width}x{height} {focus:?}: the open pane draws a title"
                        );
                        assert!(
                            !table_rows(&frame, TableTag::Peek).is_empty(),
                            "{width}x{height} {focus:?}: the open pane draws at least one line"
                        );
                    }
                } else {
                    // Below 120 columns the pane is not drawn and
                    // draws no poll: focus and selection keep working
                    // on the tables.
                    assert!(
                        frame.peek_title.is_empty()
                            && table_rows(&frame, TableTag::Peek).is_empty(),
                        "{width}x{height} {focus:?}: no peek below 120 columns"
                    );
                    assert!(
                        crate::peek::ask_for(&app).is_none(),
                        "{width}x{height} {focus:?}: no poll where no pane draws"
                    );
                }
            }
            // Closed: nothing drawn, zero calls.
            let mut closed = open_app();
            closed.peek.open = false;
            let frame = home_frame(
                &closed.home,
                closed.snapshot.as_ref(),
                closed.selected.as_deref(),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                height,
                false,
                &[],
                "",
                true,
            );
            assert!(
                frame.peek_title.is_empty() && table_rows(&frame, TableTag::Peek).is_empty(),
                "{width}x{height}: the closed pane draws nothing"
            );
            assert!(
                crate::peek::ask_for(&closed).is_none(),
                "{width}x{height}: the closed pane makes zero peek calls"
            );
        }
    }

    #[test]
    fn no_size_collapses_limits_to_its_title() {
        // Ticket 1341: the seventh UI-review pass on #1176 asked
        // for a stored screen with Limits collapsed to its title,
        // or a note why no size reaches it. Sizing hands out
        // all-or-nothing chrome (`share`): a table that cannot
        // afford its top border, header, rule and bottom border
        // hides instead (its title clears, so Tab skips it). The
        // collapsed form is therefore always the full chrome with
        // a scroll count, blessed at 60x20 in both glyph sets,
        // short and long peek. Sweep the supported sizes: a drawn
        // Limits always carries its rule, and a hidden Limits draws
        // nothing at all.
        let doc = fixture_doc();
        let mut long = vec![prow("Peek: repo-b#7 worker running (following)")];
        long.extend((0..40).map(|n| prow(&format!("19:40:{n:02} tail line {n}"))));
        let mut short = vec![prow("Peek: repo-b#7 worker running (following)")];
        short.extend((0..3).map(|n| prow(&format!("19:40:0{n} tail line {n}"))));
        let empty: Vec<Vec<CellSeg>> = Vec::new();
        for width in [40u16, 50, 60, 70, 79, 80, 99, 100, 119, 120] {
            for height in 12..=24u16 {
                for focus in [Pane::NeedsYou, Pane::Agents, Pane::Limits, Pane::Peek] {
                    for fold in [false, true] {
                        for (kind, peek) in [("closed", &empty), ("short", &short), ("long", &long)]
                        {
                            let state = HomeState {
                                focus,
                                fold_ended: fold,
                                view_width: width as usize,
                                view_height: height as usize,
                                ..HomeState::default()
                            };
                            let frame = home_frame(
                                &state,
                                Some(&doc),
                                Some("agent-b2"),
                                3,
                                crate::render::Outage::Live { read_s: None },
                                width,
                                height,
                                false,
                                peek,
                                "",
                                true,
                            );
                            let tag = format!("{width}x{height} {focus:?} fold={fold} {kind}");
                            let halves: Vec<_> = frame
                                .body
                                .iter()
                                .flat_map(|line| line.halves.iter())
                                .filter(|half| half.table == TableTag::Limits)
                                .collect();
                            if frame.limits_title.is_empty() {
                                assert!(
                                    halves.is_empty(),
                                    "{tag}: a hidden Limits draws nothing, got {:?}",
                                    frame.limits_block()
                                );
                            } else {
                                assert!(
                                    !table_rule(&frame, TableTag::Limits).is_empty(),
                                    "{tag}: a drawn Limits keeps its rule, never title-only, got {:?}",
                                    frame.limits_block()
                                );
                            }
                        }
                    }
                }
            }
        }
    }
}
