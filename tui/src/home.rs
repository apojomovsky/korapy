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
use crate::keys::{help_text, hint_text, Action};
use crate::layout::{breakpoint, Areas, Breakpoint, Pane};
use crate::model::{AgentRow, NeedsYouItem, Section, Snapshot};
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
/// tier, failures `err`. The frame windows rows and tones together,
/// so windowing can never part a row from its colour.
fn needs_body(
    state: &HomeState,
    snapshot: &Snapshot,
    now: Option<f64>,
    ascii: bool,
    compact: bool,
) -> Vec<(String, Tone)> {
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
        return rows;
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
        return rows;
    }
    for (index, item) in items.iter().enumerate() {
        let mark = if state.focus == Pane::NeedsYou && index == state.need_cursor {
            "> "
        } else {
            "  "
        };
        rows.push((format!("{mark}{}", need_head(item, now, ascii)), Tone::You));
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
    rows
}

/// The Needs-you pane lines over the snapshot's own items. The
/// buffer renderer T5 draws calls this; `home_lines` below is the
/// same content with the rest of the Home screen around it. The
/// cursor mark shows only while the pane holds focus, so focus is
/// never read from a stray mark. When `compact` holds, only the
/// cursor item keeps its why/do lines; the frame sets it when the
/// full detail would overflow the visible rows.
pub fn home_needs_block(
    state: &HomeState,
    snapshot: &Snapshot,
    now: Option<f64>,
    ascii: bool,
    compact: bool,
) -> Vec<String> {
    needs_body(state, snapshot, now, ascii, compact)
        .into_iter()
        .map(|(line, _)| line)
        .collect()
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

/// The Running-now pane rows in snapshot order, each with its
/// tone: the status word's hue (running accent, quiet warn, lost
/// and failed err, ended idle), the folded line idle. The frame
/// windows rows and tones together, so windowing can never part a
/// row from its colour.
fn agents_body(
    state: &HomeState,
    snapshot: &Snapshot,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    narrow: bool,
) -> Vec<(String, Tone)> {
    if snapshot.agents.is_none() || snapshot.section_is_error("agents") {
        // Ticket 1547: like Needs you above, an errored agents section
        // names its section once in the header data-problem line and
        // carries only the short word plus detail here.
        if snapshot.section_is_error("agents") {
            let detail = match &snapshot.agents {
                Some(crate::model::Section::Error { error }) => error.as_deref(),
                _ => None,
            };
            return vec![
                (words::AGENTS_TITLE.to_string(), Tone::Text),
                (words::data_problem_card_line("agents", detail), Tone::Err),
            ];
        }
        return vec![
            (words::AGENTS_TITLE.to_string(), Tone::Text),
            (words::AGENTS_FAILED.to_string(), Tone::Err),
        ];
    }
    let rows = agent_rows(snapshot, state.fold_ended);
    let mut out = vec![(
        format!("{} ({})", words::AGENTS_TITLE, rows.len()),
        Tone::Text,
    )];
    for row in &rows {
        // The selection mark stays on the selected row while either
        // list-adjacent pane holds focus: Esc returns focus to Running
        // now but the open peek still follows the same row, so the
        // mark must survive the Peek focus too.
        let mark = if matches!(state.focus, Pane::Agents | Pane::Peek)
            && selected.is_some_and(|id| Some(id) == row.id.as_deref())
        {
            ">"
        } else {
            " "
        };
        let tone = crate::theme::tone_for_status(row_status(row));
        if narrow {
            out.extend(
                agent_lines_narrow(row, now, ascii, mark)
                    .into_iter()
                    .map(|line| (line, tone)),
            );
        } else {
            out.push((agent_line(row, now, ascii, mark), tone));
        }
    }
    let hidden = ended_count(snapshot);
    if state.fold_ended && hidden > 0 {
        out.push((words::ended_line(hidden), Tone::Idle));
    }
    out
}

/// The Running-now pane lines in snapshot order. The buffer
/// renderer T5 draws calls this; `home_lines` below is the same
/// content with the rest of the Home screen around it. The selected
/// mark shows only while the pane holds focus, so focus is never
/// read from a stray mark.
pub fn home_agents_block(
    state: &HomeState,
    snapshot: &Snapshot,
    selected: Option<&str>,
    now: Option<f64>,
    ascii: bool,
    narrow: bool,
) -> Vec<String> {
    agents_body(state, snapshot, selected, now, ascii, narrow)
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

/// The chip line: the loop chip plus every `limits.verdict[]` chip
/// the server sent, each in brackets, in document order. Chips carry
/// no counts the server did not send; a chip whose tone falls outside
/// the server's chip vocabulary (`limits.TONES`: `ok`, `warn`,
/// `held`) stays off the screen. The server repeats the loop pause
/// inside the verdict (`_held_chips` emits `Loop paused` and `Loop
/// frozen`), so when the derived pause chip shows those two server
/// texts stay off: the pause still reads once, and the `N ticket(s)
/// held` chips keep their place.
pub fn chip_line(snapshot: &Snapshot) -> Option<String> {
    let running = loop_chip(snapshot);
    let mut chips: Vec<String> = Vec::new();
    if let Some(chip) = running.as_deref() {
        chips.push(format!("[{chip}]"));
    }
    if let Some(limits) = snapshot.limits.as_ref() {
        for chip in &limits.verdict {
            if !matches!(chip.tone.as_deref(), Some("ok" | "warn" | "held")) {
                continue;
            }
            let Some(text) = chip.text.as_deref() else {
                continue;
            };
            let text = crate::render::clean(text);
            if text.is_empty() {
                continue;
            }
            // The duplication only exists when the pause shows: a
            // running countdown never coincides with a server loop
            // chip, so a verbatim pause text then stays on the line
            // like any other server-sent chip.
            if running.as_deref() == Some(words::LOOP_PAUSED)
                && (text == "Loop paused" || text == "Loop frozen")
            {
                continue;
            }
            chips.push(format!("[{text}]"));
        }
    }
    if chips.is_empty() {
        return None;
    }
    Some(chips.join(" "))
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

/// The needs-you item an `Enter` opened the detail view for: the kind
/// and ref that identify it across polls, so a refetch that reorders
/// the list never shows the wrong ticket behind the view.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct NeedDetail {
    /// The item kind (`decision`, `stuck`, `doctor`, ...).
    pub kind: String,
    /// The item ref (`repo-a#38`), empty when the item names none.
    pub ref_: String,
}

/// The detail identity for the cursor item, when the list names one.
pub fn need_detail_for(snapshot: Option<&Snapshot>, cursor: usize) -> Option<NeedDetail> {
    let doc = snapshot?;
    let items = needs_items(doc);
    let item = items.get(cursor)?;
    Some(NeedDetail {
        kind: item.kind.clone().unwrap_or_default(),
        ref_: item.ref_.clone().unwrap_or_default(),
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
    if ticket.is_some() {
        lines.push(format!(
            "{}{}",
            words::DETAIL_ANSWER_LABEL,
            words::answer_command(&reference)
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
    peek: &[String],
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
    );
    match pane {
        Pane::NeedsYou => !frame.needs_title.is_empty(),
        Pane::Agents => !frame.agents_title.is_empty(),
        Pane::Limits => {
            !frame.limits_title.is_empty()
                && frame.limits_rule.is_some()
                && !frame.limits_rows.is_empty()
        }
        Pane::Peek => !frame.peek_title.is_empty() && frame.peek_rule.is_some(),
    }
}

/// Whether `Enter` may park focus on the Limits pane: the one Tab
/// predicate, so both keys agree on where Limits can show its title,
/// its rule and a row.
pub fn limits_takes_focus(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    peek: &[String],
) -> bool {
    pane_draws(Pane::Limits, state, snapshot, selected, peek)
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
    peek: &[String],
) {
    if pane_draws(state.focus, state, snapshot, selected, peek) {
        return;
    }
    let open = !peek.is_empty();
    let mut candidate = focus_next(state.focus, open);
    for _ in 0..4 {
        if pane_draws(candidate, state, snapshot, selected, peek) {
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
    peek: &[String],
    step: fn(Pane, bool) -> Pane,
) -> Pane {
    let open = !peek.is_empty();
    let first = step(state.focus, open);
    let mut candidate = first;
    for _ in 0..3 {
        if pane_draws(candidate, state, snapshot, selected, peek) {
            return candidate;
        }
        candidate = step(candidate, open);
    }
    if pane_draws(candidate, state, snapshot, selected, peek) {
        candidate
    } else {
        first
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
/// action spends the pending count by resolving alone. The focus
/// order depends on `peek`: Tab walks the peek pane only while it is
/// drawn, and the probe reads the same lines the frame lays out, so
/// a skipped pane can never be a drawn one.
pub fn on_action(
    state: &mut HomeState,
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    action: Action,
    peek: &[String],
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
        Action::FocusNext => {
            state.focus = advance_focus(state, selected.as_deref(), snapshot, peek, focus_next);
        }
        Action::FocusPrev => {
            state.focus = advance_focus(state, selected.as_deref(), snapshot, peek, focus_prev);
        }
        Action::JumpNeeds => state.focus = Pane::NeedsYou,
        Action::JumpAgents => state.focus = Pane::Agents,
        // The `gp` jump moves focus to the peek pane while it is
        // open and stays quiet otherwise, so focus never parks
        // where no pane shows.
        Action::JumpPeek => {
            if !peek.is_empty() {
                state.focus = Pane::Peek;
            }
        }
        Action::Help => state.show_help = !state.show_help,
        _ => {}
    }
    Vec::new()
}

/// The heavy rule marking the focused pane's title: a full-width
/// run under the title, never colour alone. ASCII mirrors it with
/// `=`. Shared with the peek block the draw path lays out.
pub(crate) fn focus_rule(width: usize, ascii: bool) -> String {
    let mark = if ascii { '=' } else { '\u{2501}' };
    std::iter::repeat_n(mark, width).collect()
}

/// One laid-out Home screen: the header rows (title, verdict, chips
/// and data problems), the two pane blocks with their focus rules,
/// the hint bar, and the side-by-side geometry. Rows are already
/// windowed to the visible height: the cursor row is always inside
/// the window, and the header and hint rows stay fixed while the
/// cursor moves. `draw_home` renders this; `home_lines` flattens it
/// for the text screens, so both paths show the same rows.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HomeFrame {
    /// Title, verdict, chips and data-problem lines.
    pub header: Vec<String>,
    /// The tone per header line, aligned with `header`.
    pub header_tones: Vec<Tone>,
    /// The Needs-you title line.
    pub needs_title: String,
    /// The heavy rule under the title, when the pane holds focus.
    pub needs_rule: Option<String>,
    /// The visible Needs-you rows (scrolled to the cursor).
    pub needs_rows: Vec<String>,
    /// The tone per Needs-you row, aligned with `needs_rows`.
    pub needs_tones: Vec<Tone>,
    /// The Running-now title line.
    pub agents_title: String,
    /// The heavy rule under the title, when the pane holds focus.
    pub agents_rule: Option<String>,
    /// The visible Running-now rows (scrolled to the selection).
    pub agents_rows: Vec<String>,
    /// The Limits title line (empty while the pane shows no rows).
    pub limits_title: String,
    /// The heavy rule under the title, when the pane holds focus.
    pub limits_rule: Option<String>,
    /// The visible Limits rows, from the top (the pane holds no
    /// cursor, so it never scrolls to one).
    pub limits_rows: Vec<String>,
    /// The tone per Running-now row, aligned with `agents_rows`.
    pub agents_tones: Vec<Tone>,
    /// The active `/` query, threaded from the app state so the draw
    /// path styles every matched span. Empty while no query is kept;
    /// the text flattening below carries no style, so plain output
    /// stays clean.
    pub highlight: String,
    /// The hint bar for the focused pane.
    pub hint: String,
    /// Which pane holds focus.
    pub focus: Pane,
    /// Whether the panes sit side by side (100 columns and over).
    pub side_by_side: bool,
    /// The left column width in side-by-side mode.
    pub left_width: usize,
    /// The peek pane title (empty while the pane is hidden).
    pub peek_title: String,
    /// The heavy rule under the peek title, when the pane holds focus.
    pub peek_rule: Option<String>,
    /// The visible peek rows under the title.
    pub peek_rows: Vec<String>,
}

impl HomeFrame {
    /// The Needs-you block: title, rule and rows.
    pub fn needs_block(&self) -> Vec<String> {
        let mut block = vec![self.needs_title.clone()];
        if let Some(rule) = &self.needs_rule {
            block.push(rule.clone());
        }
        block.extend(self.needs_rows.iter().cloned());
        block
    }

    /// The Running-now block: title, rule and rows.
    pub fn agents_block(&self) -> Vec<String> {
        let mut block = vec![self.agents_title.clone()];
        if let Some(rule) = &self.agents_rule {
            block.push(rule.clone());
        }
        block.extend(self.agents_rows.iter().cloned());
        block
    }

    /// The peek block: title, rule and rows. Empty while the pane is
    /// hidden, so a closed pane costs no rows.
    pub fn peek_block(&self) -> Vec<String> {
        if self.peek_title.is_empty() {
            return Vec::new();
        }
        let mut block = vec![self.peek_title.clone()];
        if let Some(rule) = &self.peek_rule {
            block.push(rule.clone());
        }
        block.extend(self.peek_rows.iter().cloned());
        block
    }

    /// The Limits block: title, rule and rows. An empty title means
    /// the pane shows no rows at this size, so the block stays out.
    pub fn limits_block(&self) -> Vec<String> {
        if self.limits_title.is_empty() {
            return Vec::new();
        }
        let mut block = vec![self.limits_title.clone()];
        if let Some(rule) = &self.limits_rule {
            block.push(rule.clone());
        }
        block.extend(self.limits_rows.iter().cloned());
        block
    }

    /// Flatten the frame to full-width screen lines: the header, the
    /// panes (Needs you beside Running now, the peek block and
    /// Limits full width below, or all stacked with minimum
    /// heights), and the fixed bottom hint row. Empty blocks stay
    /// out, so the help overlay is the help text plus the hint bar
    /// only.
    pub fn flatten(&self) -> Vec<String> {
        let mut lines = self.body_lines();
        lines.push(self.hint.clone());
        lines
    }

    /// The flattened frame without the hint bar: the `--plain`
    /// print shares the one frame assembly but names no keys.
    pub fn flatten_without_hint(&self) -> Vec<String> {
        self.body_lines()
    }

    /// The header and the panes without the hint row: the one body
    /// both flattenings share, so the plain print can never drift
    /// from the screen.
    fn body_lines(&self) -> Vec<String> {
        let mut lines = self.header.clone();
        if self.side_by_side {
            let left = self.needs_block();
            let right = self.agents_block();
            let rows = left.len().max(right.len());
            for index in 0..rows {
                let l = left.get(index).map(String::as_str).unwrap_or("");
                let r = right.get(index).map(String::as_str).unwrap_or("");
                let mut line = pad_to(l, self.left_width);
                line.push(' ');
                line.push_str(r);
                lines.push(line);
            }
            lines.extend(self.peek_block());
            lines.extend(self.limits_block());
        } else {
            if !self.needs_title.is_empty() {
                lines.extend(self.needs_block());
            }
            if !self.agents_title.is_empty() {
                lines.extend(self.agents_block());
            }
            lines.extend(self.peek_block());
            lines.extend(self.limits_block());
        }
        lines
    }
}

/// Pad a line with spaces to a column width (never cuts: the
/// renderer truncates to the real width with its marker). Widths
/// count display columns through [`crate::table::pad_to`], so wide
/// glyphs never push the right-hand pane out of alignment.
fn pad_to(line: &str, width: usize) -> String {
    crate::table::pad_to(line, width)
}

/// The window of rows keeping the cursor line visible: from the top
/// while the cursor fits, then sliding so the cursor stays visible.
/// `cursor` is the display-line index of the cursor (the `>` mark),
/// or `None` with no mark to keep. Rows span `row_lines` display
/// lines (two on narrow terminals): the cap snaps to whole rows and
/// the window never splits a row, so a half row never reaches the
/// screen. Rows and their tones window as one tuple, so a row never
/// parts from its colour.
fn window<T: Clone>(rows: &[T], cursor: Option<usize>, cap: usize, row_lines: usize) -> Vec<T> {
    let row_lines = row_lines.max(1);
    let cap = (cap / row_lines).max(1) * row_lines;
    if rows.len() <= cap {
        return rows.to_vec();
    }
    let first = match cursor {
        Some(at) => {
            // The cursor occupies a whole row: keep its last line
            // visible, then snap back to a row start.
            let mut first = (at + row_lines).saturating_sub(cap);
            first -= first % row_lines;
            while first + cap <= at {
                first += row_lines;
            }
            first
        }
        None => 0,
    };
    rows.iter().skip(first).take(cap).cloned().collect()
}

/// The display-line index of the cursor mark, when the pane shows
/// one. Only a focused pane carries a mark, so an unfocused pane
/// always windows from the top.
fn cursor_line(rows: &[String]) -> Option<usize> {
    rows.iter().position(|line| line.starts_with('>'))
}

/// Window the Limits rows into the leftover body rows: no leftover
/// rows means no pane, one shows the title only, and the focus rule
/// joins the title from two up. The rows fill the rest from the top
/// (the pane holds no cursor, so it never scrolls to one).
fn limits_window(
    content: Vec<String>,
    focused: bool,
    total: usize,
    width: usize,
    ascii: bool,
) -> (String, Option<String>, Vec<String>) {
    if total == 0 {
        return (String::new(), None, Vec::new());
    }
    let rule = (focused && total >= 2).then(|| focus_rule(width, ascii));
    let rule_h = usize::from(rule.is_some());
    let rows = content
        .into_iter()
        .take(total.saturating_sub(1 + rule_h))
        .collect();
    (words::LIMITS_TITLE.to_string(), rule, rows)
}
/// Split windowed rows back into lines and their tones: the text
/// path flattens the lines, the draw path styles them.
fn split_rows(rows: Vec<(String, Tone)>) -> (Vec<String>, Vec<Tone>) {
    rows.into_iter().unzip()
}

/// Lay out the Home screen at a size. Panes share the rows between
/// the fixed header and the fixed hint bar: side by side from 100
/// columns up (each column gets the full body height), stacked below
/// that. The lists size first at their natural height (compacted as
/// T2 built when the full detail would overflow); the open peek pane
/// takes only what is left (the whole body on narrow terminals while
/// focused), so the lists keep their rows and scroll under the
/// cursor; Limits reads full width below from the rows nobody else
/// fills. Detail that would overflow compacts first (only the
/// cursor item keeps its why/do lines) and scrolls after that. The
/// `peek` lines arrive already width-cut (empty while the pane is
/// hidden); the frame only windows them to the rows left.
#[allow(clippy::too_many_arguments)]
pub fn home_frame(
    state: &HomeState,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    ascii: bool,
    peek: &[String],
    highlight: &str,
) -> HomeFrame {
    let wide = breakpoint(width, height) == Breakpoint::Wide;
    // Side by side splits 60/40 for Needs you: its why lines stop
    // cutting at the column edge on wide screens.
    let left_width = (width as usize) * 3 / 5;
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
    let hint = hint_text(state.focus, width, enter_word);
    // The header rows and their tones stay aligned through every
    // push below, so the text path and the draw path show the same
    // rows. Out, the title reads in the error tone beside the
    // unchanged panes: the last good data stays visible, marked.
    // Before the first read the cold title reads in the error tone
    // too, with the tunnel hint below it and no list-fallback
    // lines: those name a different, wrong failure for this state.
    let title_tone = if outage.is_outage() {
        Tone::Err
    } else {
        Tone::Text
    };
    let mut header = vec![(title_line(snapshot, age_s, outage), title_tone)];
    let empty_peek = || (String::new(), None, Vec::new());
    let Some(doc) = snapshot else {
        if state.show_help {
            for line in help_text().lines() {
                header.push((line.to_string(), Tone::Text));
            }
            let (header, header_tones) = split_rows(header);
            let (peek_title, peek_rule, peek_rows) = empty_peek();
            return HomeFrame {
                header,
                header_tones,
                needs_title: String::new(),
                needs_rule: None,
                needs_rows: Vec::new(),
                needs_tones: Vec::new(),
                agents_title: String::new(),
                agents_rule: None,
                agents_rows: Vec::new(),
                limits_title: String::new(),
                limits_rule: None,
                limits_rows: Vec::new(),
                agents_tones: Vec::new(),
                highlight: String::new(),
                hint,
                focus: state.focus,
                side_by_side: false,
                left_width,
                peek_title,
                peek_rule,
                peek_rows,
            };
        }
        if outage.cold().is_some() {
            header.push((words::TUNNEL_HINT.to_string(), Tone::Text));
            let (header, header_tones) = split_rows(header);
            let (peek_title, peek_rule, peek_rows) = empty_peek();
            return HomeFrame {
                header,
                header_tones,
                needs_title: String::new(),
                needs_rule: None,
                needs_rows: Vec::new(),
                needs_tones: Vec::new(),
                agents_title: String::new(),
                agents_rule: None,
                agents_rows: Vec::new(),
                limits_title: String::new(),
                limits_rule: None,
                limits_rows: Vec::new(),
                agents_tones: Vec::new(),
                highlight: String::new(),
                hint,
                focus: state.focus,
                side_by_side: false,
                left_width,
                peek_title,
                peek_rule,
                peek_rows,
            };
        }
        header.push((words::VERDICT_UNAVAILABLE.to_string(), Tone::Text));
        let (header, header_tones) = split_rows(header);
        let (peek_title, peek_rule, peek_rows) = empty_peek();
        return HomeFrame {
            header,
            header_tones,
            needs_title: words::NEEDS_YOU_TITLE.to_string(),
            needs_rule: None,
            needs_rows: vec![words::LIST_FAILED.to_string()],
            needs_tones: vec![Tone::Err],
            agents_title: words::AGENTS_TITLE.to_string(),
            agents_rule: None,
            agents_rows: vec![words::AGENTS_FAILED.to_string()],
            limits_title: String::new(),
            limits_rule: None,
            limits_rows: Vec::new(),
            agents_tones: vec![Tone::Err],
            highlight: String::new(),
            hint,
            focus: state.focus,
            side_by_side: wide,
            left_width,
            peek_title,
            peek_rule,
            peek_rows,
        };
    };
    if state.show_help {
        for line in help_text().lines() {
            header.push((line.to_string(), Tone::Text));
        }
        let (header, header_tones) = split_rows(header);
        let (peek_title, peek_rule, peek_rows) = empty_peek();
        return HomeFrame {
            header,
            header_tones,
            needs_title: String::new(),
            needs_rule: None,
            needs_rows: Vec::new(),
            needs_tones: Vec::new(),
            agents_title: String::new(),
            agents_rule: None,
            agents_rows: Vec::new(),
            limits_title: String::new(),
            limits_rule: None,
            limits_rows: Vec::new(),
            agents_tones: Vec::new(),
            highlight: String::new(),
            hint,
            focus: state.focus,
            side_by_side: false,
            left_width,
            peek_title,
            peek_rule,
            peek_rows,
        };
    }
    let now = doc.fleet_header.as_ref().and_then(|h| h.now);
    header.push((verdict_line(Some(doc)), Tone::Text));
    if let Some(chips) = chip_line(doc) {
        header.push((chips, Tone::Text));
    }
    for problem in data_problems(doc) {
        header.push((problem, Tone::Err));
    }
    let narrow = breakpoint(width, height) == Breakpoint::Narrow;
    let body = (height as usize).saturating_sub(header.len() + 1);
    // The stacked minimum heights: four rows for Needs you, four
    // for Running now (each counting its title, its focused rule
    // and its rows, so a narrow row never splits). The row priority
    // is the lists first (every row), then the hint bar (already
    // fixed above the body), then the open peek (what the user just
    // asked to open), then Limits, which collapses to its title plus
    // at most its first meter row while the peek is open (a lone
    // spare row never survives the list minimums, so a title alone
    // reaches no size) and is never drawn at the expense of a list
    // row or the peek minimum. While Limits holds focus it still needs its
    // title, its rule and at least one row to take focus: Tab only
    // parks where all three can show.
    const NEEDS_MIN: usize = 4;
    const AGENTS_MIN: usize = 4;
    // One pane block is its title, its focus rule (the focused
    // pane only: an unfocused title carries no rule) and its rows.
    let needs_rule_h = usize::from(state.focus == Pane::NeedsYou);
    let agents_rule_h = usize::from(state.focus == Pane::Agents);
    let block_h = |len: usize, rule_h: usize| len + 1 + rule_h;
    let full_needs: Vec<(String, Tone)> = {
        let mut block = needs_body(state, doc, now, ascii, false);
        block.drain(..).skip(1).collect()
    };
    let compact_needs: Vec<(String, Tone)> = {
        let mut block = needs_body(state, doc, now, ascii, true);
        block.drain(..).skip(1).collect()
    };
    let agents_rows: Vec<(String, Tone)> = {
        let mut block = agents_body(state, doc, selected, now, ascii, narrow);
        block.drain(..).skip(1).collect()
    };
    // The lists size first at their natural height (compacted as T2
    // built when the full detail would overflow), and the open peek
    // pane takes only what is left. On narrow terminals the focused
    // peek takes the whole body (the one `Areas` fullscreen rule).
    // The focused rule rides inside the peek share, so the marker and
    // body lines never lose their last row to it. A focused peek is
    // always drawn, so focus never parks on an invisible rule.
    let fullscreen = Areas::layout(width, height, state.focus).peek_fullscreen && !peek.is_empty();
    let peek_rule_h = usize::from(state.focus == Pane::Peek && !peek.is_empty());
    // The natural lists height: the taller column side by side, the
    // stacked sum below that. Overflow reads past the body so the
    // fallback below (the old minimums) owns that case alone.
    let lists_natural = if wide {
        let full_col =
            block_h(full_needs.len(), needs_rule_h).max(block_h(agents_rows.len(), agents_rule_h));
        let compact_col = block_h(compact_needs.len(), needs_rule_h)
            .max(block_h(agents_rows.len(), agents_rule_h));
        if full_col <= body {
            full_col
        } else if compact_col <= body {
            compact_col
        } else {
            body.saturating_add(1)
        }
    } else {
        let full_h =
            block_h(full_needs.len(), needs_rule_h) + block_h(agents_rows.len(), agents_rule_h);
        let compact_h =
            block_h(compact_needs.len(), needs_rule_h) + block_h(agents_rows.len(), agents_rule_h);
        if full_h <= body {
            full_h
        } else if compact_h <= body {
            compact_h
        } else {
            body.saturating_add(1)
        }
    };
    // The open peek pane keeps a minimum of its title, its focus
    // rule and one body line once drawn, so an exact-fit body never
    // sizes it to zero rows while it still polls. When the lists
    // leave less than that, the old minimums own the frame instead
    // and the lists scroll under the cursor.
    const PEEK_MIN_BASE: usize = 2;
    let peek_min = PEEK_MIN_BASE + peek_rule_h;
    let peek_h = if peek.is_empty() {
        0
    } else if fullscreen {
        (peek.len() + peek_rule_h).min(body)
    } else if lists_natural + peek_min <= body {
        (peek.len() + peek_rule_h).min(body.saturating_sub(lists_natural))
    } else {
        // Overflow: the lists alone (compacted) already fill the
        // body, so the peek takes only the rows the lists do not
        // need, never fewer than its minimum, capped at its
        // natural length. Only when even the minimum does not fit
        // alongside the natural lists do the lists scroll, losing
        // as few rows as possible. The minimum keeps a drawn pane
        // whenever the body holds one, so the open pane never
        // vanishes while it still polls.
        let peek_natural = peek.len() + peek_rule_h;
        let leftover = body.saturating_sub(lists_natural);
        peek_natural.min(peek_min.max(leftover)).min(body)
    };
    // The lists hide entirely when nothing is left (the focused
    // peek owns the body) instead of crowding one row in.
    let lists_body = body.saturating_sub(peek_h);
    let (peek_title, peek_rule, peek_rows) = if peek_h == 0 {
        (String::new(), None, Vec::new())
    } else {
        let rule_h = usize::from(state.focus == Pane::Peek);
        let rows = peek
            .iter()
            .skip(1)
            .take(peek_h.saturating_sub(1 + rule_h))
            .cloned()
            .collect();
        (
            peek[0].clone(),
            (state.focus == Pane::Peek).then(|| focus_rule(width as usize, ascii)),
            rows,
        )
    };
    let needs_title = format!("{} ({})", words::NEEDS_YOU_TITLE, needs_items(doc).len());
    let agents_title = format!(
        "{} ({})",
        words::AGENTS_TITLE,
        agent_rows(doc, state.fold_ended).len()
    );
    // Window one pane's rows into a row cap, keeping the cursor
    // visible. The title and the focus rule ride above the window.
    // Agent rows span two display lines on narrow terminals, so the
    // window snaps to whole rows there. Rows and tones window as one
    // tuple, so a row never parts from its colour.
    //
    //
    // The lists keep the whole region the peek pane leaves while it
    // is open: Limits is sized afterwards from whatever rows the
    // lists leave unused, never by shrinking the lists first. With
    // the pane closed the old reserve keeps Limits visible exactly
    // as the no-peek layout does; with a long peek open Limits
    // collapses to its title (or hides) instead of dropping a list
    // row.
    let reserve = if peek_h == 0 {
        let limits_min = if state.focus == Pane::Limits { 3 } else { 2 };
        if lists_body >= NEEDS_MIN + AGENTS_MIN + limits_min {
            limits_min
        } else if lists_body > NEEDS_MIN + AGENTS_MIN {
            1
        } else {
            0
        }
    } else {
        0
    };
    let row_lines: usize = if narrow { 2 } else { 1 };
    let fit = |rows: &[(String, Tone)], cap: usize, row_lines: usize| {
        let strings: Vec<String> = rows.iter().map(|(line, _)| line.clone()).collect();
        window(rows, cursor_line(&strings), cap, row_lines)
    };
    // The lists lay out in the rows the peek pane leaves after the
    // natural-first sizing above: nothing left hides the lists
    // entirely (the focused peek owns the body).
    let hide_lists = lists_body == 0;
    let (needs_title, needs_rows, needs_tones, agents_title, agents_rows, agents_tones) =
        if hide_lists {
            (
                String::new(),
                Vec::new(),
                Vec::new(),
                String::new(),
                Vec::new(),
                Vec::new(),
            )
        } else if wide {
            let col = lists_body.saturating_sub(reserve);
            let mut needs_rows = full_needs;
            if block_h(needs_rows.len(), needs_rule_h) > col {
                needs_rows = compact_needs;
            }
            let cap = col.saturating_sub(1 + needs_rule_h);
            let (needs_rows, needs_tones) = split_rows(fit(&needs_rows, cap, 1));
            let cap = col.saturating_sub(1 + agents_rule_h);
            let (agents_rows, agents_tones) = split_rows(fit(&agents_rows, cap, row_lines));
            (
                needs_title,
                needs_rows,
                needs_tones,
                agents_title,
                agents_rows,
                agents_tones,
            )
        } else {
            let full_h =
                block_h(full_needs.len(), needs_rule_h) + block_h(agents_rows.len(), agents_rule_h);
            let compact_h = block_h(compact_needs.len(), needs_rule_h)
                + block_h(agents_rows.len(), agents_rule_h);
            // The Needs-you cap in stacked mode: everything when it
            // fits, the compact detail when that fits, else the minimum
            // share.
            let split = lists_body.saturating_sub(reserve);
            let needs_cap = if full_h <= split {
                block_h(full_needs.len(), needs_rule_h)
            } else if compact_h <= split {
                block_h(compact_needs.len(), needs_rule_h)
            } else {
                NEEDS_MIN.max(split.saturating_sub(AGENTS_MIN))
            };
            let chosen = if full_h <= lists_body {
                &full_needs
            } else {
                &compact_needs
            };
            let (needs_rows, needs_tones) =
                split_rows(fit(chosen, needs_cap.saturating_sub(1 + needs_rule_h), 1));
            // Running now takes the region minus what Needs you actually
            // fills after windowing, so unused needs rows hand down to
            // the agents instead of blanking above the hint bar.
            let needs_actual = 1 + needs_rule_h + needs_rows.len();
            let agents_cap = split.saturating_sub(needs_actual);
            let (agents_rows, agents_tones) = split_rows(fit(
                &agents_rows,
                agents_cap.saturating_sub(1 + agents_rule_h),
                row_lines,
            ));
            (
                needs_title,
                needs_rows,
                needs_tones,
                agents_title,
                agents_rows,
                agents_tones,
            )
        };
    // Limits reads the rows the lists leave unused in their region,
    // so the lists keep their rows and Limits reads the few rows
    // under them. Nothing left hides it, like the lists above.
    let lists_used = if hide_lists {
        0
    } else if wide {
        (1 + needs_rule_h + needs_rows.len()).max(1 + agents_rule_h + agents_rows.len())
    } else {
        1 + needs_rule_h + needs_rows.len() + 1 + agents_rule_h + agents_rows.len()
    };
    let (limits_title, limits_rule, limits_rows) = limits_window(
        crate::limits::home_limits_block(doc, ascii),
        state.focus == Pane::Limits,
        lists_body.saturating_sub(lists_used),
        width as usize,
        ascii,
    );
    let right_width = (width as usize).saturating_sub(left_width + 1);
    let (header, header_tones) = split_rows(header);
    HomeFrame {
        header,
        header_tones,
        needs_title,
        needs_rule: if hide_lists {
            None
        } else if state.focus == Pane::NeedsYou {
            Some(if wide {
                focus_rule(left_width, ascii)
            } else {
                focus_rule(width as usize, ascii)
            })
        } else {
            None
        },
        needs_rows,
        needs_tones,
        agents_title,
        agents_rule: if hide_lists {
            None
        } else if state.focus == Pane::Agents {
            Some(if wide {
                focus_rule(right_width, ascii)
            } else {
                focus_rule(width as usize, ascii)
            })
        } else {
            None
        },
        agents_rows,
        limits_title,
        limits_rule,
        limits_rows,
        agents_tones,
        highlight: highlight.to_string(),
        hint,
        focus: state.focus,
        side_by_side: wide && !hide_lists,
        left_width,
        peek_title,
        peek_rule,
        peek_rows,
    }
}

/// The Home screen lines at a size: title, verdict, chips,
/// data-problem lines, Needs-you, Running-now, Limits and the hint
/// bar. The help overlay replaces the panes while open. The bar and the
/// overlay both come from the one key table, so they can never
/// disagree. Panes sit side by side from 100 columns up and stack
/// below that; the header rows and the hint bar stay fixed while a
/// pane scrolls under its cursor.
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
    peek: &[String],
    highlight: &str,
) -> Vec<String> {
    if breakpoint(width, height) == Breakpoint::TooSmall {
        return vec![words::too_small_line(width, height)];
    }
    // The text flattening carries no style: matched spans are
    // styled in the draw path from the threaded query, so the
    // plain print stays clean while the screen highlights.
    home_frame(
        state, snapshot, selected, age_s, outage, width, height, ascii, peek, highlight,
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
) -> Vec<String> {
    home_frame(
        state,
        snapshot,
        selected,
        age_s,
        outage,
        80,
        u16::MAX,
        ascii,
        &[],
        "",
    )
    .flatten_without_hint()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::keys::hint_bar;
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
    fn the_down_title_keeps_the_host_and_names_the_last_good_age() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(Some(&doc), 40, crate::render::Outage::Down { cold: None }),
            "host-1  Cannot reach the server; showing data from 40 s ago."
        );
    }

    #[test]
    fn the_live_title_keeps_the_as_of_freshness() {
        let doc = fixture_doc();
        assert_eq!(
            title_line(Some(&doc), 3, crate::render::Outage::Live { read_s: None }),
            "host-1  data as of 19:42:16, 3 s old"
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
            "host-1  Server slow (6 s); showing data from 40 s ago."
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
            "host-1  data as of 19:42:16, 3 s old (read 3 s)"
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
            "Cannot reach the server at 127.0.0.1:84[2J20; retrying in 5 s.",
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
        );
        assert_eq!(
            frame.header[0],
            "host-1  Cannot reach the server; showing data from 40 s ago."
        );
        assert_eq!(frame.header_tones[0], Tone::Err);
        assert_eq!(
            frame
                .header
                .iter()
                .filter(|line| line.contains(words::CANNOT_REACH))
                .count(),
            1,
            "the outage reads once, got {:?}",
            frame.header
        );
        assert!(
            frame
                .header
                .contains(&"7 things need you (2 running, 1 waiting, 1 held).".to_string()),
            "the verdict stays, got {:?}",
            frame.header
        );
        assert!(
            !frame.needs_rows.is_empty() && !frame.agents_rows.is_empty(),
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
        );
        assert_eq!(live.header_tones[0], Tone::Text);
        assert!(
            !live.header[0].contains(words::CANNOT_REACH),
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
        );
        assert_eq!(
            frame.header[0],
            "Cannot reach the server at 127.0.0.1:8420; retrying in 2 s."
        );
        assert_eq!(frame.header_tones[0], Tone::Err);
        assert_eq!(
            frame
                .header
                .iter()
                .filter(|line| line.contains(words::CANNOT_REACH_AT))
                .count(),
            1,
            "the outage reads once, got {:?}",
            frame.header
        );
        assert!(
            frame.header.contains(&words::TUNNEL_HINT.to_string()),
            "the body says what to do, got {:?}",
            frame.header
        );
        let body =
            frame.header.join("\n") + &frame.needs_rows.join("\n") + &frame.agents_rows.join("\n");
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
        );
        assert!(
            !live.header[0].contains(words::CANNOT_REACH_AT),
            "waiting names no outage, got {:?}",
            live.header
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
        );
        let header = frame.header.join("\n");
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
        );
        let header = frame.header.join("\n");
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
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
        assert_eq!(selected.as_deref(), Some("agent-b2"));
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveUp, &[]);
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveUp, &[]);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a9"),
            "motions clamp at the first row"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::LastRow, &[]);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a8"),
            "ended rows stay folded"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::FirstRow, &[]);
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
        );
        assert_eq!(selected.as_deref(), Some("agent-a1"));
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::MoveCount(-2),
            &[],
        );
        assert_eq!(selected.as_deref(), Some("agent-a9"));
        state.view_height = 4;
        on_action(&mut state, &mut selected, Some(&doc), Action::HalfDown, &[]);
        assert_eq!(
            selected.as_deref(),
            Some("agent-a1"),
            "half of 4 rows is two"
        );
        on_action(&mut state, &mut selected, Some(&doc), Action::HalfUp, &[]);
        assert_eq!(selected.as_deref(), Some("agent-a9"));
    }

    #[test]
    fn motions_follow_the_focused_pane() {
        let doc = fixture_doc();
        let mut state = HomeState::default();
        assert_eq!(state.focus, Pane::NeedsYou);
        let mut selected = Some("agent-a9".to_string());
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
        assert_eq!(state.need_cursor, 1, "needs-you moves on its pane");
        assert_eq!(selected.as_deref(), Some("agent-a9"), "agents stay put");
        state.focus = Pane::Peek;
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
        assert_eq!(state.need_cursor, 1, "peek scrolling belongs to T3");
    }

    #[test]
    fn tab_cycles_focus_and_jumps_land() {
        // Tab walks the drawn panes: with the peek pane closed it
        // cycles Needs you, Running now, Limits; open, the peek
        // pane joins after Limits. Tab never parks focus where no
        // rule or cursor can show.
        let doc = fixture_doc();
        let peek_open = vec![
            "Peek: repo-b#7 worker running (following)".to_string(),
            "19:40:00 curve summary written".to_string(),
        ];
        let closed: &[String] = &[];
        let mut state = HomeState::default();
        let mut selected = None;
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
        );
        assert_eq!(state.focus, Pane::Agents);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
        );
        assert_eq!(state.focus, Pane::Limits);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            closed,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            closed,
        );
        assert_eq!(state.focus, Pane::Limits);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            closed,
        );
        assert_eq!(state.focus, Pane::Agents, "`h` steps focus back");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpNeeds,
            closed,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::JumpAgents,
            closed,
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
        );
        assert_eq!(state.focus, Pane::Peek, "`gp` jumps to the open pane");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek_open,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            &peek_open,
        );
        assert_eq!(state.focus, Pane::Peek);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            &peek_open,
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
            "Peek: repo-b#7 worker running (following)".to_string(),
            "19:40:00 curve summary written".to_string(),
        ];
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20), (40, 12)] {
            for open in [false, true] {
                let mut state = HomeState::default();
                state.view_width = width as usize;
                state.view_height = height as usize;
                let mut selected = Some("agent-b2".to_string());
                let peek: &[String] = if open { &peek_open } else { &[] };
                for action in [
                    Action::FocusNext,
                    Action::JumpPeek,
                    Action::FocusNext,
                    Action::FocusPrev,
                    Action::FocusPrev,
                    Action::JumpPeek,
                    Action::FocusNext,
                ] {
                    on_action(&mut state, &mut selected, Some(&doc), action, peek);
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
                    );
                    let rules = usize::from(frame.needs_rule.is_some())
                        + usize::from(frame.agents_rule.is_some())
                        + usize::from(frame.limits_rule.is_some())
                        + usize::from(frame.peek_rule.is_some());
                    assert_eq!(
                        rules, 1,
                        "{width}x{height} after {action:?} (open={open}): one rule, got {frame:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn tab_skips_a_limits_pane_that_draws_no_block() {
        // The N1 mirror: an overflowing snapshot at a small size
        // leaves the body no rows for Limits (the wide columns fill
        // it), so Tab must skip it instead of parking focus where no
        // rule can show.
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
        let hidden = home_frame(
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
        );
        assert!(
            hidden.limits_title.is_empty(),
            "limits really draws nothing here, got {:?}",
            hidden.limits_title
        );
        let mut selected = None;
        state.focus = Pane::Agents;
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &[],
        );
        assert_eq!(state.focus, Pane::NeedsYou, "Tab skips the hidden Limits");
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusPrev,
            &[],
        );
        assert_eq!(state.focus, Pane::Agents, "Shift-Tab skips it back");
        // And the framed screen still carries exactly one focus rule.
        for pane in [Pane::NeedsYou, Pane::Agents] {
            state.focus = pane;
            let frame = home_frame(
                &state,
                Some(&doc),
                selected.as_deref(),
                0,
                crate::render::Outage::Live { read_s: None },
                100,
                10,
                false,
                &[],
                "",
            );
            let rules = usize::from(frame.needs_rule.is_some())
                + usize::from(frame.agents_rule.is_some())
                + usize::from(frame.limits_rule.is_some());
            assert_eq!(rules, 1, "{pane:?} still marks one rule");
        }
    }

    #[test]
    fn the_chip_line_shows_once_and_limits_keeps_a_meter_row() {
        // The N1 screen pins: the loop and verdict chips read in the
        // header only, never again inside Limits, while a meter row
        // still reaches the small stacked screen.
        let doc = fixture_doc();
        let state = HomeState::default();
        for (width, height) in [(80u16, 24u16), (60, 20)] {
            let text = home_lines(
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
            )
            .join("\n");
            assert_eq!(
                text.matches("[Loop running").count(),
                1,
                "{width}x{height}: the chip text shows once, got {text:?}"
            );
            assert!(
                text.lines().any(|line| line.contains("of cap")),
                "{width}x{height}: a meter row shows, got {text:?}"
            );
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
        )
        .join("\n");
        assert_eq!(
            text.matches("the quota section failed to build").count(),
            1,
            "the stem sentence shows once, got {text:?}"
        );
        assert!(
            text.contains("provider: Data problem: boom"),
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
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[]);
        assert_eq!(state.focus, Pane::NeedsYou, "a drawn focus stays");
        state.focus = Pane::Peek;
        ensure_focus_visible(&mut state, Some(&doc), Some("agent-b2"), &[]);
        assert_eq!(
            state.focus,
            Pane::NeedsYou,
            "a stranded Peek focus moves to the next drawn pane, got {:?}",
            state.focus
        );
    }

    #[test]
    fn limits_takes_focus_only_where_it_can_show_title_rule_and_row() {
        // The one Tab/Enter predicate: the fixture draws Limits at
        // 80x24, hides it at 40x12, and draws nothing with no
        // snapshot at all.
        let doc = fixture_doc();
        let mut state = HomeState::default();
        state.view_width = 80;
        state.view_height = 24;
        assert!(
            limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[]),
            "the fixture draws Limits at 80x24"
        );
        state.view_width = 60;
        state.view_height = 20;
        assert!(
            limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[]),
            "60x20 keeps the Limits title, rule and a meter row"
        );
        state.view_width = 40;
        state.view_height = 12;
        assert!(
            !limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &[]),
            "40x12 leaves Limits a title only"
        );
        assert!(
            !limits_takes_focus(&state, None, None, &[]),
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
            text.contains("Answer: gh issue view 38 -R repo-a"),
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
            text.contains("Ticket URL: https://example.com/repo-a/[2J38"),
            "the cleaned URL shows, got {text:?}"
        );
        let yanked = need_link_for(Some(&doc), &detail, addr)
            .expect("a hostile but well-schemed URL still yanks");
        assert_eq!(yanked, "https://example.com/repo-a/[2J38");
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
        // Identity is kind+ref, and the snapshot never sends two
        // items sharing both: if it ever does, the first in sent
        // order wins for the lines and the link alike.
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
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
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
        on_action(&mut state, &mut selected, Some(&doc), Action::Help, &[]);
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
        )
        .join("\n");
        assert!(shown.contains("every version 1 key"), "got {shown:?}");
        assert!(shown.contains("refetch"), "got {shown:?}");
        assert!(shown.contains(&hint_bar(state.focus, Some(words::DETAILS_WORD))));
        on_action(&mut state, &mut selected, Some(&doc), Action::Help, &[]);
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
            Some(
                "[Loop running, next pass in 3 min] [2 tickets wait on a limit] \
                 [1 reading too old to trust] [1 ticket held]"
                    .to_string()
            )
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
    fn the_chip_line_names_every_sent_verdict_chip_in_order() {
        let doc = fixture_doc();
        let line = chip_line(&doc).expect("fixture chips a line");
        for chip in [
            "[Loop running, next pass in 3 min]",
            "[2 tickets wait on a limit]",
            "[1 reading too old to trust]",
            "[1 ticket held]",
        ] {
            assert!(
                line.contains(chip),
                "chip line names {chip:?}, got {line:?}"
            );
        }
        let loop_at = line.find("[Loop running").expect("loop chip first");
        let wait_at = line.find("[2 tickets").expect("waiting chip placed");
        assert!(loop_at < wait_at, "loop chip leads, got {line:?}");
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
        let line = chip_line(&doc).expect("paused loop chips a line");
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "paused loop with no plan still chips paused, got {line:?}"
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
        let line = chip_line(&doc).expect("paused drive chips a line");
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "paused drive with no holds still chips paused, got {line:?}"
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
        let line = chip_line(&doc).expect("paused loop chips a line");
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "paused names the pause, got {line:?}"
        );
        assert!(
            !line.contains("brand-new") && !line.contains("no tone"),
            "an unknown tone stays off the screen, got {line:?}"
        );
    }

    #[test]
    fn a_server_loop_pause_chip_never_doubles_the_derived_chip() {
        // The server repeats the loop pause inside `limits.verdict`
        // (`_held_chips` emits `Loop paused` / `Loop frozen`), so a
        // real paused snapshot would chip the pause twice without the
        // skip: once derived, once verbatim.
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = Some(true);
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop paused".to_string()),
            });
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some("1 ticket held".to_string()),
            });
        }
        let line = chip_line(&doc).expect("paused loop chips a line");
        assert_eq!(
            line.matches("[Loop paused]").count(),
            1,
            "the pause chips once, got {line:?}"
        );
        assert!(
            line.contains("[1 ticket held]"),
            "held-ticket chips keep their place, got {line:?}"
        );
    }

    #[test]
    fn a_server_frozen_chip_never_doubles_the_derived_pause() {
        // Frozen reads as the derived `Loop paused` chip, so the
        // server's `Loop frozen` verdict text stays off the line.
        let mut doc = fixture_doc();
        doc.holds.as_mut().unwrap().loop_state.paused = None;
        doc.holds.as_mut().unwrap().loop_state.frozen = Some(true);
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop frozen".to_string()),
            });
        }
        let line = chip_line(&doc).expect("frozen loop chips a line");
        assert!(
            line.contains("[Loop paused]") && !line.contains("Loop frozen"),
            "frozen names the pause once, got {line:?}"
        );
    }

    #[test]
    fn a_running_loop_keeps_a_verbatim_pause_text_it_did_not_derive() {
        // The skip only applies when the derived chip is present: a
        // running loop leaves a server `Loop paused` text alone.
        let mut doc = fixture_doc();
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(crate::model::VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop paused".to_string()),
            });
        }
        let line = chip_line(&doc).expect("running loop chips a line");
        assert!(
            line.contains("next pass") && line.contains("[Loop paused]"),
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
        assert!(lines[1].contains("needs_you"), "got {lines:?}");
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
        )
        .join("\n");
        assert_eq!(
            text.matches("needs_you").count(),
            1,
            "the section name reads once, got {text:?}"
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
                lines[0].contains(section),
                "{section} error names its section, got {lines:?}"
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
            );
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
                text.contains(&hint_bar(state.focus, Some(words::OPEN_WORD))),
                "width {width}: hint bar, got {text:?}"
            );
            assert!(
                text.contains("> \u{25cf} running repo-b#7"),
                "width {width}: selected row marked on its focused pane, got {text:?}"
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
        )
        .join("\n");
        assert!(
            text.contains("> \u{25c6} Decision"),
            "needs-you marks its cursor, got {text:?}"
        );
        assert!(
            !text.contains("> \u{25cf}"),
            "agents stays unmarked while needs-you holds focus, got {text:?}"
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
        );
        assert!(frame.needs_rule.is_some());
        assert!(frame.agents_rule.is_none());
        assert!(
            frame
                .needs_rule
                .as_deref()
                .unwrap()
                .chars()
                .all(|c| c == '\u{2501}'),
            "unicode rule is the heavy run, got {:?}",
            frame.needs_rule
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
        );
        assert!(frame.agents_rule.is_some());
        assert!(frame.needs_rule.is_none());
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
        );
        assert!(
            ascii
                .agents_rule
                .as_deref()
                .unwrap()
                .chars()
                .all(|c| c == '='),
            "ASCII rule mirrors the heavy run, got {:?}",
            ascii.agents_rule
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
        )
        .join("\n");
        assert!(
            text.contains("> \u{25cf} running repo-b#7"),
            "agents marks the selection on its focused pane, got {text:?}"
        );
        assert!(
            !text.contains("> \u{25c6}"),
            "needs-you stays unmarked while agents holds focus, got {text:?}"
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
        )
        .join("\n");
        assert!(
            text.contains("host-1  data as of"),
            "the title row stays fixed, got {text:?}"
        );
        assert!(
            text.contains("> \u{25c6} Decision"),
            "cursor 0 shows at the top, got {text:?}"
        );
        for _ in 0..6 {
            on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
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
        assert!(
            scrolled.contains("> \u{25c6}"),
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
    fn stacked_layout_hands_unused_needs_rows_to_the_agents() {
        // The N3 rule, now across three panes: unused rows hand down
        // (Needs you to Running now to Limits) and no blank row sits
        // above the hint bar. At 80x24 every agent row fits and
        // Limits reads the leftover rows; at 60x20 the panes share
        // the body and Limits keeps its title and one row.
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
        );
        assert!(!frame.side_by_side);
        let lines = frame.flatten();
        assert_eq!(
            lines.len(),
            24,
            "no blank row above the hint, got {lines:?}"
        );
        // Assert on the Running-now section's own rows: the same
        // ticket text also appears in Needs you, so the joined
        // screen cannot prove every agent row fits.
        let agents_text = frame.agents_rows.join("\n");
        for repo in ["repo-a#41", "repo-b#7", "repo-a#42", "repo-a#40"] {
            assert!(
                agents_text.contains(repo),
                "agents keep {repo}, got {agents_text:?}"
            );
        }
        assert_eq!(
            frame.limits_title,
            words::LIMITS_TITLE,
            "limits reads the leftover rows"
        );
        assert!(
            frame.limits_rows.len() >= 2,
            "limits shows rows at 80x24, got {:?}",
            frame.limits_rows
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
        );
        assert_eq!(small.flatten().len(), 20, "no blank row at 60x20");
        assert_eq!(
            small.limits_title,
            words::LIMITS_TITLE,
            "limits keeps its rows at 60x20"
        );
        assert_eq!(
            small.limits_rows.len(),
            1,
            "one row under Running now, got {:?}",
            small.limits_rows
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
        on_action(&mut state, &mut selected, Some(&doc), Action::MoveDown, &[]);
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
        )
        .join("\n");
        assert!(scrolled.contains("repo-b#7"), "got {scrolled:?}");
        assert!(
            scrolled.contains("    worker 20m"),
            "the selected row arrives whole, got {scrolled:?}"
        );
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
        );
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
    fn a_long_peek_leaves_every_list_row_drawn() {
        // The lists size first: with a short or a 40-line peek
        // open, and with the pane closed, every Needs-you head and
        // every Running-now row is still drawn at 80x24 and 120x40,
        // folded or not, the peek taking only what is left and
        // Limits collapsing (to its title plus at most one row, or
        // hiding) instead of dropping a list row. The Running-now
        // block is searched on its own: the same ticket text also
        // appears in Needs you, so the joined screen cannot prove
        // every agent row fits. At 60x20 the body holds 16 rows
        // while the compacted lists need 15 and even the peek
        // minimum needs 2, so exactly one list row scrolls under the
        // cursor there by design; the optimum test below pins that
        // minimum loss at that size.
        let doc = fixture_doc();
        let mut long = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        long.extend((0..40).map(|n| format!("19:40:{n:02} tail line {n}")));
        let mut short = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        short.extend((0..3).map(|n| format!("19:40:0{n} tail line {n}")));
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            for fold in [false, true] {
                for (kind, peek) in [("short", &short), ("long", &long)] {
                    for open in [true, false] {
                        let state = HomeState {
                            focus: Pane::Agents,
                            fold_ended: fold,
                            ..HomeState::default()
                        };
                        let lines: &[String] = if open { peek } else { &[] };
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
                        );
                        let tag = format!("{width}x{height} fold={fold} {kind} open={open}");
                        let needs = frame.needs_block().join("\n");
                        for item in needs_items(&doc) {
                            let head = item.title.as_deref().unwrap_or("");
                            assert!(
                                needs.contains(head),
                                "{tag}: the needs-you row {head:?} stays drawn, got {needs:?}"
                            );
                        }
                        let agents = frame.agents_block().join("\n");
                        for row in agent_rows(&doc, fold) {
                            let reference = ticket_ref(row);
                            assert!(
                                agents.contains(&reference),
                                "{tag}: the running-now row {reference:?} stays drawn, got {agents:?}"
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
                        let rules = [
                            frame.needs_rule.is_some(),
                            frame.agents_rule.is_some(),
                            frame.peek_rule.is_some(),
                        ]
                        .into_iter()
                        .filter(|on| *on)
                        .count();
                        assert_eq!(rules, 1, "{tag}: one focus rule only");
                    }
                }
            }
        }
    }

    #[test]
    fn overflow_sizes_lose_only_one_list_row() {
        // At 60x20 the body holds 16 rows (20 minus the 3 header
        // rows and the hint bar) while the compacted lists need 15
        // and even the peek minimum needs 2: 15 + 2 = 17 > 16, so
        // the lists must scroll, and the overflow branch loses as
        // few rows as possible, exactly one content line. Every
        // Needs-you head stays, the open peek keeps its title and one
        // line, Limits hides, and exactly one focus rule shows.
        // Folded, every agent row stays and only the folded ended
        // summary scrolls; unfolded, four of the five rows stay with
        // the selection visible. (The closed 60x20 frame is T2's
        // reserve path and still scrolls there too; this ticket owns
        // the open pane only.)
        let doc = fixture_doc();
        let mut long = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        long.extend((0..40).map(|n| format!("19:40:{n:02} tail line {n}")));
        let mut short = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        short.extend((0..3).map(|n| format!("19:40:0{n} tail line {n}")));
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
                );
                let tag = format!("60x20 fold={fold} {kind} open");
                let needs = frame.needs_block().join("\n");
                for item in needs_items(&doc) {
                    let head = item.title.as_deref().unwrap_or("");
                    assert!(
                        needs.contains(head),
                        "{tag}: the needs-you row {head:?} stays drawn, got {needs:?}"
                    );
                }
                let agents = frame.agents_block().join("\n");
                assert!(
                    agents.contains("repo-b#7"),
                    "{tag}: the selected row stays drawn, got {agents:?}"
                );
                // Four of five content lines: every folded agent row,
                // or four of five unfolded rows.
                assert_eq!(
                    frame.agents_rows.len(),
                    4,
                    "{tag}: only one list row scrolls, got {agents:?}"
                );
                if fold {
                    for reference in ["repo-a#41", "repo-b#7", "repo-a#42", "repo-a#40"] {
                        assert!(
                            agents.contains(reference),
                            "{tag}: the running-now row {reference:?} stays drawn, got {agents:?}"
                        );
                    }
                } else {
                    for reference in ["repo-a#41", "repo-b#7", "repo-a#42"] {
                        assert!(
                            agents.contains(reference),
                            "{tag}: the running-now row {reference:?} stays drawn, got {agents:?}"
                        );
                    }
                }
                assert!(
                    !frame.peek_title.is_empty() && frame.peek_rows.len() == 1,
                    "{tag}: the open peek keeps its title and one line, got {:?}",
                    frame.peek_rows
                );
                assert!(
                    frame.limits_title.is_empty() && frame.limits_rows.is_empty(),
                    "{tag}: Limits hides instead of taking a list row"
                );
                let rules = [
                    frame.needs_rule.is_some(),
                    frame.agents_rule.is_some(),
                    frame.peek_rule.is_some(),
                ]
                .into_iter()
                .filter(|on| *on)
                .count();
                assert_eq!(rules, 1, "{tag}: one focus rule only");
            }
        }
    }

    #[test]
    fn tab_skips_limits_when_a_long_peek_collapses_it() {
        // With a 40-line peek open at 80x24 Limits collapses to its
        // title (or hides) instead of taking rows from the lists, so
        // Tab walks Needs you, Running now and the peek pane only.
        let doc = fixture_doc();
        let mut peek = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        peek.extend((0..40).map(|n| format!("19:40:{n:02} tail line {n}")));
        let mut state = HomeState {
            focus: Pane::Agents,
            view_width: 80,
            view_height: 24,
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
            &peek,
            "",
        );
        assert!(
            frame.limits_rows.is_empty(),
            "the long peek collapses Limits, got {:?}",
            frame.limits_rows
        );
        assert!(
            !limits_takes_focus(&state, Some(&doc), Some("agent-b2"), &peek),
            "a collapsed Limits takes no Tab focus"
        );
        let mut selected = Some("agent-b2".to_string());
        // Exactly one focus rule rides the screen after every key
        // while Limits stays collapsed.
        let one_rule = |state: &HomeState| {
            let frame = home_frame(
                state,
                Some(&doc),
                Some("agent-b2"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                24,
                false,
                &peek,
                "",
            );
            let rules = [
                frame.needs_rule.is_some(),
                frame.agents_rule.is_some(),
                frame.peek_rule.is_some(),
            ]
            .into_iter()
            .filter(|on| *on)
            .count();
            assert_eq!(rules, 1, "one focus rule only, got {:?}", state.focus);
        };
        one_rule(&state);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek,
        );
        assert_eq!(
            state.focus,
            Pane::Peek,
            "Tab skips the collapsed Limits for the peek pane"
        );
        one_rule(&state);
        on_action(
            &mut state,
            &mut selected,
            Some(&doc),
            Action::FocusNext,
            &peek,
        );
        assert_eq!(state.focus, Pane::NeedsYou);
        one_rule(&state);
    }

    #[test]
    fn a_long_peek_at_60x20_keeps_minimums_and_one_rule() {
        // At 60x20 the body holds 16 rows while the unfolded lists
        // need 15 and the open peek minimum needs 2, so the lists
        // scroll under the cursor there by design: even so the open
        // peek still draws its title and a line, every drawn pane
        // keeps at least its title and a row, exactly one focus rule
        // shows, and Limits collapses instead of taking list rows.
        let doc = fixture_doc();
        let mut peek = vec!["Peek: repo-b#7 worker running (following)".to_string()];
        peek.extend((0..40).map(|n| format!("19:40:{n:02} tail line {n}")));
        for open in [true, false] {
            let state = HomeState {
                focus: Pane::Agents,
                fold_ended: false,
                ..HomeState::default()
            };
            let lines: &[String] = if open { &peek } else { &[] };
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
            );
            assert!(
                !frame.needs_title.is_empty() && !frame.needs_rows.is_empty(),
                "open={open}: Needs you keeps its title and a row"
            );
            assert!(
                !frame.agents_title.is_empty() && !frame.agents_rows.is_empty(),
                "open={open}: Running now keeps its title and a row"
            );
            if open {
                assert!(
                    !frame.peek_title.is_empty() && !frame.peek_rows.is_empty(),
                    "the open peek draws its title and a line"
                );
                assert!(
                    frame.limits_rows.is_empty(),
                    "the long peek collapses Limits, got {:?}",
                    frame.limits_rows
                );
            }
            let rules = [
                frame.needs_rule.is_some(),
                frame.agents_rule.is_some(),
                frame.peek_rule.is_some(),
            ]
            .into_iter()
            .filter(|on| *on)
            .count();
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
                        text: format!("tail line {n}"),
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
            // the worker still polls while the pane is drawn.
            for focus in [Pane::Peek, Pane::Agents] {
                let mut app = open_app();
                app.home.focus = focus;
                let peek =
                    crate::peek::render(&app.peek, app.snapshot.as_ref(), width as usize, false);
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
                );
                let rules = [
                    frame.needs_rule.is_some(),
                    frame.agents_rule.is_some(),
                    frame.peek_rule.is_some(),
                ]
                .into_iter()
                .filter(|on| *on)
                .count();
                assert_eq!(rules, 1, "{width}x{height} {focus:?}: one focus rule only");
                assert!(
                    !frame.peek_title.is_empty(),
                    "{width}x{height} {focus:?}: the open pane draws a title"
                );
                assert!(
                    !frame.peek_rows.is_empty(),
                    "{width}x{height} {focus:?}: the open pane draws at least one line"
                );
                assert!(
                    crate::peek::ask_for(&app).is_some(),
                    "{width}x{height} {focus:?}: the open pane polls"
                );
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
            );
            assert!(
                frame.peek_title.is_empty() && frame.peek_rows.is_empty(),
                "{width}x{height}: the closed pane draws nothing"
            );
            assert!(
                crate::peek::ask_for(&closed).is_none(),
                "{width}x{height}: the closed pane makes zero peek calls"
            );
        }
    }
}
