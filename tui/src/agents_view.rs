//! The Agents screen: one ruled table of every agent.
//!
//! Reached by `a` from Home and by `:agents`; `Esc` and `q` both go
//! back Home. The table formats only what the snapshot sends: every
//! field comes from the snapshot's agent items, `RUNNING` counts the
//! snapshot's own `now` minus `started_at` (never the machine
//! clock), and `STARTED BY` reads the unit-name prefix table below,
//! `?` for an id it does not recognise. Failed and lost agents are
//! rows too, marked with the glyph and word Home uses and listed
//! after the live ones; ended agents fold under `za` exactly like on
//! Home.

use crate::model::{Section, Snapshot};
use crate::table::{self, Align, Cut, Size};
use crate::theme::Tone;
use crate::{glyphs, words};

/// Who started the agent, by unit-name prefix.
///
/// The snapshot carries no starter field: the loop, a coordinator
/// and a hand launch all register plain agent entries, so the screen
/// reads the agent id's prefix through this table instead. When
/// several prefixes open an id, the longest wins. An id no prefix
/// opens reads `?`: the screen never invents a starter. The
/// maintainer edits this table (and its `docs/20` copy) when a new
/// launcher arrives.
pub const STARTED_BY_PREFIXES: &[(&str, &str)] = &[
    ("korapy-coord-", "coordinator"),
    ("korapy-hand-", "hand"),
    ("korapy-agent-", "loop"),
    ("coord-", "coordinator"),
    ("hand-", "hand"),
    ("agent-", "loop"),
];

/// The starter word for one agent id, or `?` for an id no prefix
/// opens (including a missing one).
pub fn started_by(id: Option<&str>) -> &'static str {
    let Some(id) = id else {
        return "?";
    };
    let mut word = "?";
    let mut taken = 0;
    for (prefix, name) in STARTED_BY_PREFIXES {
        if prefix.len() > taken && id.starts_with(prefix) {
            word = name;
            taken = prefix.len();
        }
    }
    word
}

/// The run time in whole seconds from the snapshot's own clock, or
/// `None` with no reading. A start in the future reads zero, never a
/// negative run; a non-finite stamp reads as no reading.
pub fn running_secs(started_at: Option<f64>, now: Option<f64>) -> Option<u64> {
    match (started_at, now) {
        (Some(started), Some(now)) if started.is_finite() && now.is_finite() => {
            Some((now - started).max(0.0).min(u64::MAX as f64) as u64)
        }
        _ => None,
    }
}

/// The duration word for whole seconds: `41m`, `2h05`, `3d`. Under a
/// minute reads seconds, under two days reads hours with zero-padded
/// minutes, at and past two days reads whole days.
pub fn format_running_secs(secs: u64) -> String {
    if secs < 60 {
        format!("{secs}s")
    } else if secs < 3600 {
        format!("{}m", secs / 60)
    } else if secs < 2 * 86_400 {
        format!("{}h{:02}", secs / 3600, (secs % 3600) / 60)
    } else {
        format!("{}d", secs / 86_400)
    }
}

/// The `RUNNING` word for one row: the duration from the snapshot's
/// own clock, `?` with no reading (never an invented zero).
pub fn format_running(started_at: Option<f64>, now: Option<f64>) -> String {
    match running_secs(started_at, now) {
        Some(secs) => format_running_secs(secs),
        None => "?".to_string(),
    }
}

/// The short model word: the last `/` segment, cut at whitespace and
/// `:`, so a provider-qualified model still fits its column. Empty
/// (or missing) reads the web's fallback, never a blank.
pub fn short_model(model: Option<&str>) -> String {
    let cleaned = crate::render::clean(model.unwrap_or(""));
    if cleaned.is_empty() {
        return words::MODEL_NOT_RECORDED.to_string();
    }
    let after_slash = cleaned.rsplit('/').next().unwrap_or("");
    let first = after_slash.split_whitespace().next().unwrap_or("");
    let first = first.split(':').next().unwrap_or("");
    if first.is_empty() {
        words::MODEL_NOT_RECORDED.to_string()
    } else {
        first.to_string()
    }
}

/// The sort order of the table: the `s` key cycles these in order.
/// The default (and the first) is `RUNNING`, longest run first.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum SortKey {
    /// Longest run first.
    #[default]
    Running,
    /// By ticket ref.
    Ticket,
    /// By project.
    Project,
    /// By role.
    Role,
}

impl SortKey {
    /// The next sort in the `s` cycle.
    pub fn next(self) -> SortKey {
        match self {
            SortKey::Running => SortKey::Ticket,
            SortKey::Ticket => SortKey::Project,
            SortKey::Project => SortKey::Role,
            SortKey::Role => SortKey::Running,
        }
    }

    /// The column word naming the sort (the cycled column header).
    pub fn header_word(self) -> &'static str {
        match self {
            SortKey::Running => "RUNNING",
            SortKey::Ticket => "TICKET",
            SortKey::Project => "PROJECT",
            SortKey::Role => "ROLE",
        }
    }
}

/// The Agents screen slot: the one sort the table shows.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct AgentsState {
    /// The current sort order (`s` cycles it).
    pub sort: SortKey,
}

/// One table row: every cell cleaned at build time, so hostile
/// titles can never move the cursor. `live` is false for the lost,
/// failed and ended rows; `ended` only for the ended ones.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AgentLine {
    /// The agent id (selection keys on this, never a row index).
    pub id: String,
    /// The ticket ref, or `no ticket` with no reading.
    pub ticket: String,
    /// The ticket's project, or `no project` with no reading.
    pub project: String,
    /// The agent role, or `role not recorded` with no reading.
    pub role: String,
    /// The starter word from [`started_by`], `?` when unknown.
    pub started_by: &'static str,
    /// The run time in whole seconds, when both stamps read.
    pub running_secs: Option<u64>,
    /// The `RUNNING` word, `?` with no reading.
    pub running: String,
    /// The short model word.
    pub model: String,
    /// The last activity note (may be empty).
    pub doing: String,
    /// The ticket title (may be empty).
    pub title: String,
    /// The server-sent status word (`unknown` with no reading).
    pub status: String,
    /// False for lost, failed and ended rows.
    pub live: bool,
    /// True only for ended rows.
    pub ended: bool,
}

/// Every row in the snapshot's agent list, in snapshot order: a row
/// per live unit with a non-empty id. Rows with no id carry no
/// selection and never reach the screen.
pub fn build_lines(snapshot: &Snapshot) -> Vec<AgentLine> {
    let now = snapshot.fleet_header.as_ref().and_then(|h| h.now);
    let rows = match &snapshot.agents {
        Some(Section::Data(rows)) => rows,
        _ => return Vec::new(),
    };
    rows.iter()
        .filter(|row| row.id.as_deref().is_some_and(|id| !id.is_empty()))
        .map(|row| {
            let status = crate::home::row_status(row).to_string();
            AgentLine {
                id: row.id.clone().unwrap_or_default(),
                ticket: crate::render::clean(&crate::home::ticket_ref(row)),
                project: row
                    .project
                    .as_deref()
                    .map(crate::render::clean)
                    .filter(|text| !text.is_empty())
                    .unwrap_or_else(|| words::NO_PROJECT.to_string()),
                role: row
                    .role
                    .as_deref()
                    .map(crate::render::clean)
                    .filter(|text| !text.is_empty())
                    .unwrap_or_else(|| words::ROLE_NOT_RECORDED.to_string()),
                started_by: started_by(row.id.as_deref()),
                running_secs: running_secs(row.started_at, now),
                running: format_running(row.started_at, now),
                model: short_model(row.model.as_deref()),
                doing: crate::render::clean(row.doing.as_deref().unwrap_or("")),
                title: crate::render::clean(row.title.as_deref().unwrap_or("")),
                live: !matches!(status.as_str(), "lost" | "failed" | "ended"),
                ended: status == "ended",
                status,
            }
        })
        .collect()
}

/// Sort rows in place by the sort key. Live, dead and ended rows sort
/// together here; the caller partitions them after, so a sort never
/// mixes a dead row above a live one. The sort is stable: ties keep
/// snapshot order.
pub fn sort_lines(lines: &mut [AgentLine], sort: SortKey) {
    match sort {
        SortKey::Running => {
            lines.sort_by(|a, b| {
                b.running_secs
                    .unwrap_or(0)
                    .cmp(&a.running_secs.unwrap_or(0))
            });
        }
        SortKey::Ticket => {
            lines.sort_by(|a, b| a.ticket.cmp(&b.ticket));
        }
        SortKey::Project => {
            lines.sort_by(|a, b| a.project.cmp(&b.project));
        }
        SortKey::Role => {
            lines.sort_by(|a, b| a.role.cmp(&b.role));
        }
    }
}

/// The visible rows in screen order: live first, then the lost and
/// failed rows, then the ended rows unless the fold hides them. Each
/// group keeps the sort order.
pub fn visible_lines(
    snapshot: &Snapshot,
    sort: SortKey,
    fold_ended: bool,
) -> (Vec<AgentLine>, usize) {
    let mut lines = build_lines(snapshot);
    sort_lines(&mut lines, sort);
    let mut live = Vec::new();
    let mut dead = Vec::new();
    let mut ended = Vec::new();
    for line in lines {
        if line.ended {
            ended.push(line);
        } else if line.live {
            live.push(line);
        } else {
            dead.push(line);
        }
    }
    let hidden = if fold_ended { ended.len() } else { 0 };
    live.extend(dead);
    if !fold_ended {
        live.extend(ended);
    }
    (live, hidden)
}

/// The visible agent ids in screen order: selection keys on these, so
/// a worker and a reviewer on one ticket stay two rows.
pub fn visible_ids(snapshot: &Snapshot, sort: SortKey, fold_ended: bool) -> Vec<String> {
    visible_lines(snapshot, sort, fold_ended)
        .0
        .into_iter()
        .map(|line| line.id)
        .collect()
}

/// Clamp the selection to what the Agents screen shows: a selected id
/// that is still visible survives a refetch or a re-sort, anything
/// else falls back to the first visible row.
pub fn ensure_selection(
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    sort: SortKey,
    fold_ended: bool,
) {
    let Some(doc) = snapshot else {
        *selected = None;
        return;
    };
    let ids = visible_ids(doc, sort, fold_ended);
    let keep = selected
        .as_deref()
        .is_some_and(|id| ids.iter().any(|v| v == id));
    if !keep {
        *selected = ids.first().cloned();
    }
}

/// Move the selection by a signed step through the visible rows in
/// screen order, clamped at both ends like the Home motions.
pub fn step(
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    sort: SortKey,
    fold_ended: bool,
    delta: isize,
) {
    let Some(doc) = snapshot else {
        return;
    };
    let ids = visible_ids(doc, sort, fold_ended);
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

/// Jump the selection to the first or last visible row.
pub fn edge(
    selected: &mut Option<String>,
    snapshot: Option<&Snapshot>,
    sort: SortKey,
    fold_ended: bool,
    last: bool,
) {
    let Some(doc) = snapshot else {
        return;
    };
    let ids = visible_ids(doc, sort, fold_ended);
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

/// The host cap from the snapshot's capacity section: the total agent
/// slots the host allows, when the server sent it.
pub fn host_cap(snapshot: &Snapshot) -> Option<u64> {
    match &snapshot.capacity {
        Some(Section::Data(value)) => value
            .get("total_cap")
            .and_then(|cap| cap.as_u64().or_else(|| cap.as_f64().map(|n| n as u64))),
        _ => None,
    }
}

/// One count part: `7 workers` (singular for one). Multi-word roles
/// read `2 role not recorded` rather than a coined plural.
fn role_part(role: &str, count: usize) -> String {
    if count == 1 || role.contains(' ') {
        format!("{count} {role}")
    } else {
        format!("{count} {role}s")
    }
}

/// The header counts line: `9 agents (of 10): 7 workers, 2 reviewers
/// | proj-a 7, proj-b 2`. Roles lead sorted by count then name,
/// projects follow the same order. `0 agents` names no parts; the
/// host cap reads only when the snapshot carries it.
pub fn header_line(snapshot: &Snapshot) -> String {
    let lines = build_lines(snapshot);
    let total = lines.len();
    let mut out = if total == 1 {
        "1 agent".to_string()
    } else {
        format!("{total} agents")
    };
    if let Some(cap) = host_cap(snapshot) {
        out.push_str(&format!(" (of {cap})"));
    }
    if total == 0 {
        return out;
    }
    let mut roles: std::collections::BTreeMap<&str, usize> = std::collections::BTreeMap::new();
    let mut projects: std::collections::BTreeMap<&str, usize> = std::collections::BTreeMap::new();
    for line in &lines {
        *roles.entry(line.role.as_str()).or_insert(0) += 1;
        *projects.entry(line.project.as_str()).or_insert(0) += 1;
    }
    let mut role_parts: Vec<(&str, usize)> = roles.into_iter().collect();
    role_parts.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(b.0)));
    let mut project_parts: Vec<(&str, usize)> = projects.into_iter().collect();
    project_parts.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(b.0)));
    out.push_str(": ");
    out.push_str(
        &role_parts
            .iter()
            .map(|(role, count)| role_part(role, *count))
            .collect::<Vec<_>>()
            .join(", "),
    );
    out.push_str(" | ");
    out.push_str(
        &project_parts
            .iter()
            .map(|(project, count)| format!("{project} {count}"))
            .collect::<Vec<_>>()
            .join(", "),
    );
    out
}

/// One table column, in left-to-right order.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ColumnId {
    /// The short ticket ref (`repo-a#41`), cut from the left so the
    /// number survives.
    Ticket,
    /// The ticket's project.
    Project,
    /// The agent role.
    Role,
    /// The starter word from [`started_by`].
    StartedBy,
    /// The run time (`41m`, `2h05`).
    Running,
    /// The short model word.
    Model,
    /// The last activity note, cut to fit.
    Doing,
    /// The ticket title (takes the spare columns).
    Title,
}

impl ColumnId {
    /// The header word printed in the header row.
    fn header(self) -> &'static str {
        match self {
            ColumnId::Ticket => "TICKET",
            ColumnId::Project => "PROJECT",
            ColumnId::Role => "ROLE",
            ColumnId::StartedBy => "STARTED BY",
            ColumnId::Running => "RUNNING",
            ColumnId::Model => "MODEL",
            ColumnId::Doing => "DOING",
            ColumnId::Title => "TITLE",
        }
    }

    /// The fixed width contract of one column: `DOING` and `TITLE`
    /// share the spare columns, everything else holds its width.
    /// `shrink` keeps the drop story: `MODEL` yields first.
    fn spec(self) -> table::Column {
        match self {
            ColumnId::Ticket => table::Column {
                header: self.header().to_string(),
                size: Size::Min(10),
                align: Align::Left,
                cut: Cut::Left,
                shrink: 5,
            },
            ColumnId::Project => table::Column {
                header: self.header().to_string(),
                size: Size::Min(8),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 4,
            },
            ColumnId::Role => table::Column {
                header: self.header().to_string(),
                size: Size::Min(8),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 6,
            },
            ColumnId::StartedBy => table::Column {
                header: self.header().to_string(),
                size: Size::Fixed(11),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 3,
            },
            ColumnId::Running => table::Column {
                header: self.header().to_string(),
                size: Size::Fixed(7),
                align: Align::Right,
                cut: Cut::Right,
                shrink: 7,
            },
            ColumnId::Model => table::Column {
                header: self.header().to_string(),
                size: Size::Fixed(10),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 1,
            },
            ColumnId::Doing => table::Column {
                header: self.header().to_string(),
                size: Size::Flex { min: 10, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 2,
            },
            ColumnId::Title => table::Column {
                header: self.header().to_string(),
                size: Size::Flex { min: 12, weight: 2 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 8,
            },
        }
    }

    /// The cell text of one row for this column. Dead and ended rows
    /// carry the glyph and word Home uses in front of the title, so
    /// the mark is never cut away with a narrowed ticket. A row with
    /// no doing reads the empty marker (`·`, `-` under `--ascii`),
    /// never a blank the eye skips.
    fn cell(self, line: &AgentLine, ascii: bool) -> String {
        match self {
            ColumnId::Ticket => line.ticket.clone(),
            ColumnId::Project => line.project.clone(),
            ColumnId::Role => line.role.clone(),
            ColumnId::StartedBy => line.started_by.to_string(),
            ColumnId::Running => line.running.clone(),
            ColumnId::Model => line.model.clone(),
            ColumnId::Doing => {
                if line.doing.is_empty() {
                    if ascii {
                        "-".to_string()
                    } else {
                        "·".to_string()
                    }
                } else {
                    line.doing.clone()
                }
            }
            ColumnId::Title => {
                if line.live {
                    line.title.clone()
                } else {
                    format!("{} {}", glyphs::cell(&line.status, ascii), line.title)
                }
            }
        }
    }
}

/// The columns the table shows at a width: the fixed widths drop in
/// this order as the screen narrows (`MODEL`, `DOING`, `STARTED BY`,
/// `PROJECT`), keeping `TICKET`, `ROLE`, `RUNNING` and `TITLE` down
/// to 60 columns.
pub fn visible_columns(width: usize) -> Vec<ColumnId> {
    use ColumnId::*;
    let mut cols = vec![
        Ticket, Project, Role, StartedBy, Running, Model, Doing, Title,
    ];
    if width < 130 {
        cols.retain(|c| *c != Model);
    }
    if width < 110 {
        cols.retain(|c| *c != Doing);
    }
    if width < 90 {
        cols.retain(|c| *c != StartedBy);
    }
    if width < 70 {
        cols.retain(|c| *c != Project);
    }
    cols
}

/// Whether rows render two lines: under 60 columns the ticket, role
/// and run time sit on the first line and the title on the second.
pub fn two_line(width: usize) -> bool {
    width < 60
}

/// One laid-out Agents screen: the header, the counts, the ruled
/// table (or two-line rows under 60 columns) and the hint row. The
/// text path flattens the lines; the draw path styles them.
pub struct AgentsFrame {
    /// Every screen line in order, hint bar last.
    pub lines: Vec<String>,
    /// One tone per line, parallel to `lines`.
    pub tones: Vec<Tone>,
    /// The display-line index of the selected row's first line, when
    /// the selection shows on screen.
    pub selected: Option<usize>,
    /// The search query threading into the frame (the draw path
    /// highlights its spans; the text path stays clean).
    pub highlight: String,
    /// The display-line index of the column header row, when the
    /// ruled table shows (never under 60 columns, never on help).
    /// The table title rides the line before it, the heavy focus
    /// rule the line after.
    pub header_row: Option<usize>,
}

/// One body row before flattening: its display lines, its tone and
/// its agent id.
#[derive(Clone)]
struct RowBlock {
    lines: Vec<String>,
    tone: Tone,
    id: String,
}

/// The window of row blocks keeping the cursor row visible: from the
/// top while the cursor fits, then sliding so the cursor stays
/// visible. The cap snaps to whole rows, so a half row never reaches
/// the screen.
fn window_blocks(
    blocks: &[RowBlock],
    cursor: Option<usize>,
    cap: usize,
    row_lines: usize,
) -> Vec<RowBlock> {
    let row_lines = row_lines.max(1);
    let cap = (cap / row_lines).max(1) * row_lines;
    if blocks.len() * row_lines <= cap {
        return blocks.to_vec();
    }
    let first = match cursor {
        Some(at) => {
            let mut first = (at + 1).saturating_sub(cap / row_lines);
            while first + cap / row_lines <= at {
                first += 1;
            }
            first
        }
        None => 0,
    };
    blocks
        .iter()
        .skip(first)
        .take(cap / row_lines)
        .cloned()
        .collect()
}

/// The folded-ended label for the bottom border: the ended glyph and
/// word Home uses, the folded count and the unfold key.
fn folded_label(hidden: usize, ascii: bool) -> String {
    let mark = match glyphs::glyph("ended") {
        Some(g) if ascii => g.ascii,
        Some(g) => g.unicode,
        None => '-',
    };
    format!("{mark} {}, za to unfold", words::ended_line(hidden))
}

/// Lay out the Agents screen. `reserved` counts the rows the frame
/// does not own (the prompt, the go-to candidates and the hint bar),
/// so the body windows against the rows it really has; `--plain`
/// passes no reservation and an unbounded height.
#[allow(clippy::too_many_arguments)]
pub fn agents_frame(
    sort: SortKey,
    fold_ended: bool,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    width: u16,
    height: u16,
    reserved: u16,
    ascii: bool,
    show_help: bool,
    hint: String,
    highlight: &str,
) -> AgentsFrame {
    let width_usize = width as usize;
    let narrow = two_line(width_usize);
    let title = crate::home::title_line(snapshot, age_s, outage);
    let title_tone = if outage.is_outage() {
        Tone::Err
    } else {
        Tone::Text
    };
    if show_help {
        let mut lines = vec![title];
        let mut tones = vec![title_tone];
        for line in crate::keys::help_text().lines() {
            lines.push(line.to_string());
            tones.push(Tone::Text);
        }
        lines.push(hint);
        tones.push(Tone::Text);
        return AgentsFrame {
            lines,
            tones,
            selected: None,
            highlight: highlight.to_string(),
            header_row: None,
        };
    }
    let mut lines = vec![title];
    let mut tones = vec![title_tone];
    let Some(doc) = snapshot else {
        if outage.cold().is_some() {
            lines.push(words::TUNNEL_HINT.to_string());
            tones.push(Tone::Text);
        }
        lines.push(hint);
        tones.push(Tone::Text);
        return AgentsFrame {
            lines,
            tones,
            selected: None,
            highlight: highlight.to_string(),
            header_row: None,
        };
    };
    let agents_ok = matches!(&doc.agents, Some(Section::Data(_)));
    let counts = if agents_ok {
        header_line(doc)
    } else {
        words::AGENTS_FAILED.to_string()
    };
    lines.push(counts);
    tones.push(Tone::Text);
    let (rows, hidden) = if agents_ok {
        visible_lines(doc, sort, fold_ended)
    } else {
        (Vec::new(), 0)
    };
    let chrome = 1 + 1 + if narrow { 1 } else { 4 };
    let cap = (height as usize).saturating_sub(chrome + reserved as usize);
    if narrow {
        lines.push(crate::home::focus_rule(width_usize, ascii));
        tones.push(Tone::Text);
        let blocks: Vec<RowBlock> = rows
            .iter()
            .map(|line| {
                let tone = crate::theme::tone_for_status(&line.status);
                let first = format!("{} {} {}", line.ticket, line.role, line.running);
                let title = if line.live {
                    line.title.clone()
                } else {
                    format!("{} {}", glyphs::cell(&line.status, ascii), line.title)
                };
                RowBlock {
                    lines: vec![first, format!("    {title}")],
                    tone,
                    id: line.id.clone(),
                }
            })
            .collect();
        let cursor = selected.and_then(|id| blocks.iter().position(|b| b.id == id));
        let shown = window_blocks(&blocks, cursor, cap, 2);
        let more = blocks.len().saturating_sub(shown.len());
        let mut selected_at = None;
        for block in &shown {
            if selected.is_some_and(|id| block.id == id) && selected_at.is_none() {
                selected_at = Some(lines.len());
            }
            for line in &block.lines {
                lines.push(line.clone());
                tones.push(block.tone);
            }
        }
        if fold_ended && hidden > 0 {
            lines.push(words::ended_line(hidden));
            tones.push(Tone::Idle);
        }
        if more > 0 {
            lines.push(format!("{more} more"));
            tones.push(Tone::Text);
        }
        lines.push(hint);
        tones.push(Tone::Text);
        return AgentsFrame {
            lines,
            tones,
            selected: selected_at,
            highlight: highlight.to_string(),
            header_row: None,
        };
    }
    let cols = visible_columns(width_usize);
    let specs: Vec<table::Column> = cols.iter().map(|c| c.spec()).collect();
    let widths = table::fit_columns(&specs, width_usize);
    let aligns: Vec<Align> = specs.iter().map(|c| c.align).collect();
    let cuts: Vec<Cut> = specs.iter().map(|c| c.cut).collect();
    let headers: Vec<&str> = cols.iter().map(|c| c.header()).collect();
    lines.push(table::top_border(
        &format!("{} ({})", words::AGENTS_SCREEN_TITLE, rows.len()),
        &widths,
        ascii,
    ));
    tones.push(Tone::Text);
    lines.push(table::header_row(&headers, &widths, &aligns, ascii));
    tones.push(Tone::Text);
    let header_row = Some(lines.len() - 1);
    lines.push(table::underline(&widths, true, ascii));
    tones.push(Tone::Text);
    let blocks: Vec<RowBlock> = rows
        .iter()
        .map(|line| {
            let tone = crate::theme::tone_for_status(&line.status);
            let cells: Vec<String> = cols.iter().map(|c| c.cell(line, ascii)).collect();
            let refs: Vec<&str> = cells.iter().map(String::as_str).collect();
            RowBlock {
                lines: vec![table::body_row(&refs, &widths, &aligns, &cuts, ascii)],
                tone,
                id: line.id.clone(),
            }
        })
        .collect();
    let cursor = selected.and_then(|id| blocks.iter().position(|b| b.id == id));
    let shown = window_blocks(&blocks, cursor, cap, 1);
    let more = blocks.len().saturating_sub(shown.len());
    let mut selected_at = None;
    for block in &shown {
        if selected.is_some_and(|id| block.id == id) && selected_at.is_none() {
            selected_at = Some(lines.len());
        }
        lines.push(block.lines[0].clone());
        tones.push(block.tone);
    }
    let mut label_parts = Vec::new();
    if fold_ended && hidden > 0 {
        label_parts.push(folded_label(hidden, ascii));
    }
    if more > 0 {
        label_parts.push(format!("{more} more"));
    }
    let bottom = if label_parts.is_empty() {
        table::bottom_border(&[], &widths, ascii)
    } else {
        let mut labels = vec![String::new(); widths.len().saturating_sub(1)];
        labels.push(label_parts.join("  "));
        let refs: Vec<&str> = labels.iter().map(String::as_str).collect();
        table::bottom_border(&refs, &widths, ascii)
    };
    lines.push(bottom);
    tones.push(Tone::Text);
    lines.push(hint);
    tones.push(Tone::Text);
    AgentsFrame {
        lines,
        tones,
        selected: selected_at,
        highlight: highlight.to_string(),
        header_row,
    }
}

/// The lowercase heads for `--plain agents`: the coordinator's
/// printout words, so the one-shot print pastes into a chat.
pub const PLAIN_HEADS: &str = "ticket project role started by running model doing title";

/// The Agents screen lines for `--plain`: the title words Home
/// uses, the same header counts line, the lowercase heads and one
/// uncut line per row (live, then lost and failed, then ended), so
/// the print pastes into a chat or a terminal without the
/// full-screen UI. Titles are never cut. Ended rows always print: a
/// one-shot print names no keys, so it can offer no `za` to unfold
/// with. The footer sentence rides below when the read is not live,
/// exactly like the Home print.
pub fn agents_plain_lines(
    sort: SortKey,
    snapshot: Option<&Snapshot>,
    age_s: u64,
    outage: crate::render::Outage<'_>,
    ascii: bool,
) -> Vec<String> {
    let title = crate::home::title_line(snapshot, age_s, outage);
    let Some(doc) = snapshot else {
        return vec![title];
    };
    let mut lines = vec![title];
    if !matches!(&doc.agents, Some(Section::Data(_))) {
        lines.push(words::AGENTS_FAILED.to_string());
        return lines;
    }
    lines.push(header_line(doc));
    lines.push(PLAIN_HEADS.to_string());
    let (rows, _) = visible_lines(doc, sort, false);
    let cols = [
        ColumnId::Ticket,
        ColumnId::Project,
        ColumnId::Role,
        ColumnId::StartedBy,
        ColumnId::Running,
        ColumnId::Model,
        ColumnId::Doing,
        ColumnId::Title,
    ];
    for line in &rows {
        lines.push(
            cols.iter()
                .map(|c| c.cell(line, ascii))
                .collect::<Vec<_>>()
                .join(" "),
        );
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::AgentRow;

    fn row(id: &str) -> AgentRow {
        AgentRow {
            id: Some(id.to_string()),
            ..Default::default()
        }
    }

    fn full_row(
        id: &str,
        project: &str,
        repo: &str,
        number: u64,
        role: &str,
        status: &str,
        started_at: f64,
        title: &str,
    ) -> AgentRow {
        AgentRow {
            id: Some(id.to_string()),
            project: Some(project.to_string()),
            repo: Some(repo.to_string()),
            number: Some(number),
            role: Some(role.to_string()),
            model: Some("m1".to_string()),
            title: Some(title.to_string()),
            doing: Some("working".to_string()),
            status: Some(status.to_string()),
            started_at: Some(started_at),
            ..Default::default()
        }
    }

    fn doc_with(rows: Vec<AgentRow>, now: f64) -> Snapshot {
        Snapshot {
            fleet_header: Some(crate::model::FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(now),
                ..Default::default()
            }),
            agents: Some(Section::Data(rows)),
            ..Default::default()
        }
    }

    #[test]
    fn the_started_by_table_names_loop_coordinator_and_hand() {
        assert_eq!(started_by(Some("korapy-agent-repo-a-41")), "loop");
        assert_eq!(started_by(Some("agent-a9")), "loop");
        assert_eq!(started_by(Some("korapy-coord-7")), "coordinator");
        assert_eq!(started_by(Some("coord-7")), "coordinator");
        assert_eq!(started_by(Some("korapy-hand-3")), "hand");
        assert_eq!(started_by(Some("hand-3")), "hand");
    }

    #[test]
    fn an_unknown_id_starter_reads_as_a_question_mark() {
        assert_eq!(started_by(Some("mystery-9")), "?");
        assert_eq!(started_by(Some("")), "?");
        assert_eq!(started_by(None), "?");
    }

    #[test]
    fn the_duration_formatter_pins_the_ticket_values() {
        assert_eq!(format_running_secs(0), "0s");
        assert_eq!(format_running_secs(59), "59s");
        assert_eq!(format_running_secs(61), "1m");
        assert_eq!(format_running_secs(59 * 60), "59m");
        assert_eq!(format_running_secs(2 * 3600 + 5 * 60), "2h05");
        assert_eq!(format_running_secs(3 * 86_400), "3d");
    }

    #[test]
    fn the_duration_formatter_pins_its_boundaries() {
        assert_eq!(format_running_secs(60), "1m");
        assert_eq!(format_running_secs(3599), "59m");
        assert_eq!(format_running_secs(3600), "1h00");
        assert_eq!(format_running_secs(47 * 3600 + 59 * 60), "47h59");
        assert_eq!(format_running_secs(2 * 86_400), "2d");
        assert_eq!(format_running_secs(2 * 86_400 + 3600), "2d");
    }

    #[test]
    fn running_counts_the_snapshot_clock_and_reads_unknown_without_stamps() {
        assert_eq!(
            format_running(Some(100.0), Some(100.0 + 41.0 * 60.0)),
            "41m"
        );
        assert_eq!(format_running(Some(200.0), Some(100.0)), "0s");
        assert_eq!(format_running(None, Some(100.0)), "?");
        assert_eq!(format_running(Some(100.0), None), "?");
        assert_eq!(format_running(None, None), "?");
        assert_eq!(format_running(Some(f64::NAN), Some(100.0)), "?");
    }

    #[test]
    fn short_model_keeps_the_last_segment() {
        assert_eq!(short_model(Some("m1")), "m1");
        assert_eq!(short_model(Some("provider-a/model-x")), "model-x");
        assert_eq!(short_model(Some("provider-a/model-x:fast")), "model-x");
        assert_eq!(short_model(None), words::MODEL_NOT_RECORDED);
        assert_eq!(short_model(Some("")), words::MODEL_NOT_RECORDED);
    }

    #[test]
    fn sort_cycles_running_ticket_project_role() {
        assert_eq!(SortKey::Running.next(), SortKey::Ticket);
        assert_eq!(SortKey::Ticket.next(), SortKey::Project);
        assert_eq!(SortKey::Project.next(), SortKey::Role);
        assert_eq!(SortKey::Role.next(), SortKey::Running);
        assert_eq!(SortKey::default(), SortKey::Running);
    }

    #[test]
    fn columns_drop_in_order_as_the_screen_narrows() {
        use ColumnId::*;
        let all = vec![
            Ticket, Project, Role, StartedBy, Running, Model, Doing, Title,
        ];
        assert_eq!(visible_columns(140), all);
        assert_eq!(
            visible_columns(120),
            vec![Ticket, Project, Role, StartedBy, Running, Doing, Title]
        );
        assert_eq!(
            visible_columns(100),
            vec![Ticket, Project, Role, StartedBy, Running, Title]
        );
        assert_eq!(
            visible_columns(80),
            vec![Ticket, Project, Role, Running, Title]
        );
        assert_eq!(visible_columns(60), vec![Ticket, Role, Running, Title]);
        assert_eq!(visible_columns(40), vec![Ticket, Role, Running, Title]);
    }

    #[test]
    fn columns_drop_exactly_on_the_thresholds() {
        assert!(visible_columns(130).contains(&ColumnId::Model));
        assert!(!visible_columns(129).contains(&ColumnId::Model));
        assert!(visible_columns(110).contains(&ColumnId::Doing));
        assert!(!visible_columns(109).contains(&ColumnId::Doing));
        assert!(visible_columns(90).contains(&ColumnId::StartedBy));
        assert!(!visible_columns(89).contains(&ColumnId::StartedBy));
        assert!(visible_columns(70).contains(&ColumnId::Project));
        assert!(!visible_columns(69).contains(&ColumnId::Project));
        assert!(two_line(59));
        assert!(!two_line(60));
    }

    #[test]
    fn rows_sort_longest_run_first_and_stay_stable_on_ties() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-a", "proj-a", "repo-a", 1, "worker", "running", 100.0, "First",
                ),
                full_row(
                    "agent-b", "proj-a", "repo-a", 2, "worker", "running", 100.0, "Second",
                ),
                full_row(
                    "agent-c", "proj-a", "repo-a", 3, "worker", "running", 50.0, "Third",
                ),
            ],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        // agent-c ran longest (950 s), then the tied pair in snapshot order.
        assert_eq!(ids, vec!["agent-c", "agent-a", "agent-b"]);
    }

    #[test]
    fn ticket_project_and_role_sorts_keep_snapshot_order_on_ties() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-b", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
                ),
                full_row(
                    "agent-a", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
            ],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Ticket, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-a", "agent-b"]);
        let (rows, _) = visible_lines(&doc, SortKey::Project, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-b", "agent-a"]);
    }

    #[test]
    fn dead_rows_list_after_the_live_ones_with_the_home_mark() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-dead",
                    "proj-a",
                    "repo-a",
                    40,
                    "worker",
                    "failed",
                    10.0,
                    "Old",
                ),
                full_row(
                    "agent-live",
                    "proj-a",
                    "repo-a",
                    41,
                    "worker",
                    "running",
                    900.0,
                    "New",
                ),
            ],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-live", "agent-dead"]);
        let marked = ColumnId::Title.cell(&rows[1], false);
        assert!(
            marked.starts_with("✕ failed "),
            "the dead title carries the Home mark, got {marked:?}"
        );
        let live = ColumnId::Title.cell(&rows[0], false);
        assert_eq!(live, "New");
    }

    #[test]
    fn ended_rows_fold_and_unfold_like_home() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-live",
                    "proj-a",
                    "repo-a",
                    41,
                    "worker",
                    "running",
                    900.0,
                    "New",
                ),
                full_row(
                    "agent-ended",
                    "proj-a",
                    "repo-a",
                    40,
                    "worker",
                    "ended",
                    10.0,
                    "Old",
                ),
            ],
            1000.0,
        );
        let (rows, hidden) = visible_lines(&doc, SortKey::Running, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(hidden, 1);
        let (rows, hidden) = visible_lines(&doc, SortKey::Running, false);
        assert_eq!(rows.len(), 2);
        assert_eq!(hidden, 0);
        assert_eq!(rows[1].id, "agent-ended");
    }

    #[test]
    fn rows_without_an_id_never_reach_the_screen() {
        let doc = doc_with(vec![AgentRow::default(), row("agent-a")], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].id, "agent-a");
    }

    #[test]
    fn the_header_counts_roles_projects_and_the_host_cap() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
                ),
                full_row(
                    "agent-3", "proj-b", "repo-b", 3, "reviewer", "running", 100.0, "C",
                ),
            ],
            1000.0,
        );
        assert_eq!(
            header_line(&doc),
            "3 agents: 2 workers, 1 reviewer | proj-a 2, proj-b 1"
        );
        assert_eq!(host_cap(&doc), None);
    }

    #[test]
    fn the_header_shows_the_cap_when_the_snapshot_carries_it() {
        let mut doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        doc.capacity = Some(Section::Data(serde_json::json!({"total_cap": 10})));
        assert_eq!(header_line(&doc), "1 agent (of 10): 1 worker | proj-a 1");
        assert_eq!(host_cap(&doc), Some(10));
    }

    #[test]
    fn the_header_reads_zero_and_two_hundred_agents() {
        let empty = doc_with(Vec::new(), 1000.0);
        assert_eq!(header_line(&empty), "0 agents");
        let many: Vec<AgentRow> = (0..200)
            .map(|n| {
                full_row(
                    &format!("agent-{n}"),
                    "proj-a",
                    "repo-a",
                    (n + 1) as u64,
                    "worker",
                    "running",
                    100.0,
                    "Work",
                )
            })
            .collect();
        let big = doc_with(many, 1000.0);
        assert_eq!(header_line(&big), "200 agents: 200 workers | proj-a 200");
        let (rows, _) = visible_lines(&big, SortKey::Running, true);
        assert_eq!(rows.len(), 200);
    }

    #[test]
    fn hostile_titles_ride_through_clean_with_no_control_bytes() {
        let doc = doc_with(
            vec![full_row(
                "agent-1",
                "proj-a",
                "repo-a",
                1,
                "worker",
                "running",
                100.0,
                "Fix\x1b[2J the \u{0}board\x07 twice\t",
            )],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, true);
        assert_eq!(rows[0].title, "Fix[2J the board twice");
        assert!(!rows[0].title.chars().any(|c| c.is_control()));
        let frame = agents_frame(
            SortKey::Running,
            true,
            Some(&doc),
            Some("agent-1"),
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            1,
            false,
            false,
            "hint".to_string(),
            "",
        );
        for line in &frame.lines {
            assert!(
                !line.chars().any(|c| c.is_control() && c != '\n'),
                "no control byte reaches the screen, got {line:?}"
            );
        }
    }

    #[test]
    fn the_frame_keeps_the_outage_title_words() {
        // A down read names the outage in the title like Home, with
        // the last-good age beside it, so a frozen table never passes
        // for current.
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        let frame = agents_frame(
            SortKey::Running,
            true,
            Some(&doc),
            Some("agent-1"),
            40,
            crate::render::Outage::Down { cold: None },
            80,
            24,
            1,
            false,
            false,
            "hint".to_string(),
            "",
        );
        assert!(
            frame.lines[0].contains("Cannot reach the server"),
            "the outage reads in the title, got {:?}",
            frame.lines[0]
        );
    }

    #[test]
    fn the_frame_marks_the_selected_row_and_counts_lines() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 200.0, "B",
                ),
            ],
            1000.0,
        );
        for (width, height) in [(80u16, 24u16), (120u16, 40u16)] {
            let frame = agents_frame(
                SortKey::Running,
                true,
                Some(&doc),
                Some("agent-1"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                height,
                1,
                false,
                false,
                "hint".to_string(),
                "",
            );
            for line in &frame.lines {
                assert!(
                    crate::table::display_width(line) <= width as usize,
                    "no line overflows {width}, got {line:?}"
                );
            }
            assert_eq!(frame.lines.len(), frame.tones.len());
            let at = frame.selected.expect("the selection shows");
            assert!(
                frame.lines[at].contains("repo-a#1"),
                "the selected line is the agent-1 row, got {:?}",
                frame.lines[at]
            );
        }
    }

    #[test]
    fn the_narrow_frame_renders_two_lines_per_row() {
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A title",
            )],
            1000.0,
        );
        let frame = agents_frame(
            SortKey::Running,
            true,
            Some(&doc),
            Some("agent-1"),
            0,
            crate::render::Outage::Live { read_s: None },
            40,
            24,
            1,
            false,
            false,
            "hint".to_string(),
            "",
        );
        let at = frame.selected.expect("the selection shows");
        assert!(
            frame.lines[at].contains("repo-a#1"),
            "ticket, role and running lead, got {:?}",
            frame.lines[at]
        );
        assert!(
            frame.lines[at + 1].contains("A title"),
            "the title follows on its own line, got {:?}",
            frame.lines[at + 1]
        );
    }

    #[test]
    fn a_row_with_no_doing_reads_the_empty_marker() {
        let mut row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A title",
        );
        row.doing = Some(String::new());
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, true);
        assert_eq!(ColumnId::Doing.cell(&rows[0], false), "·");
        assert_eq!(ColumnId::Doing.cell(&rows[0], true), "-");
    }

    #[test]
    fn plain_prints_lowercase_heads_and_uncut_rows() {
        let long = "a very long title that no ruled table would ever fit whole ".repeat(4);
        let doc = doc_with(
            vec![
                full_row(
                    "hand-1", "proj-a", "repo-a", 41, "worker", "running", 100.0, &long,
                ),
                full_row(
                    "coord-2", "proj-b", "repo-b", 7, "reviewer", "failed", 200.0, "Short",
                ),
                full_row(
                    "agent-3", "proj-a", "repo-a", 40, "worker", "ended", 300.0, "Old",
                ),
            ],
            10_000.0,
        );
        let lines = agents_plain_lines(
            SortKey::Running,
            Some(&doc),
            3,
            crate::render::Outage::Live { read_s: None },
            false,
        );
        assert!(
            lines[1].starts_with("3 agents:"),
            "the same header counts line, got {:?}",
            lines[1]
        );
        assert_eq!(lines[2], PLAIN_HEADS);
        assert_eq!(lines.len(), 6, "title, counts, heads and one line per row");
        assert!(
            lines[3].contains(&long),
            "titles never cut, got {:?}",
            lines[3]
        );
        assert!(
            lines[3].starts_with("repo-a#41 proj-a worker hand "),
            "ticket project role starter lead, got {:?}",
            lines[3]
        );
        assert!(
            lines[4].contains("✕ failed Short"),
            "the dead row keeps the Home mark, got {:?}",
            lines[4]
        );
        assert!(
            lines[5].contains("ended Old"),
            "ended rows print (no `za` in a one-shot print), got {:?}",
            lines[5]
        );
        for line in &lines {
            assert!(
                !line.chars().any(|c| c.is_control()),
                "no control byte reaches the print, got {line:?}"
            );
        }
    }

    #[test]
    fn plain_stays_ascii_when_asked_and_names_a_failed_list() {
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "failed", 100.0, "A title",
            )],
            1000.0,
        );
        let lines = agents_plain_lines(
            SortKey::Running,
            Some(&doc),
            3,
            crate::render::Outage::Live { read_s: None },
            true,
        );
        assert!(
            lines.iter().any(|line| line.contains("x failed")),
            "the ascii mark replaces the glyph, got {lines:?}"
        );
        assert!(
            !lines.iter().any(|line| line.contains('✕')),
            "no unicode mark survives --ascii, got {lines:?}"
        );
        let mut failed = doc_with(Vec::new(), 1000.0);
        failed.agents = Some(Section::Error {
            error: Some("boom".to_string()),
        });
        let lines = agents_plain_lines(
            SortKey::Running,
            Some(&failed),
            3,
            crate::render::Outage::Live { read_s: None },
            false,
        );
        assert_eq!(
            lines.len(),
            2,
            "title plus the failed-list line, got {lines:?}"
        );
        assert_eq!(lines[1], words::AGENTS_FAILED);
    }
}
