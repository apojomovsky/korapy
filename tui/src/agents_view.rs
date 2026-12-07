//! The Agents screen: one ruled table of every agent.
//!
//! Reached by `a` from Home and by `:agents`; `Esc` and `q` both go
//! back Home. The table formats only what the snapshot sends: every
//! field comes from the snapshot's agent items, `RUNNING` counts the
//! snapshot's own `now` minus `started_at` (never the machine
//! clock), and `STARTED BY` prefers the snapshot's `started_by`
//! word when it sends one, else the unit-name prefix table below,
//! `?` when neither knows. Failed and lost agents are
//! rows too, marked with the glyph and word Home uses and listed
//! after the live ones; ended agents fold under `za` exactly like on
//! Home.

use crate::model::{Section, Snapshot};
use crate::table::{self, Align, CellSeg, Cut, Size, ToneSpan};
use crate::theme::Tone;
use crate::{glyphs, words};

/// Who started the agent, by unit-name prefix.
///
/// The snapshot's `started_by` word wins when it sends one (schema
/// 13): the loop, a coordinator and a hand launch all register plain
/// agent entries on older schemas, so the screen falls back to the
/// agent id's prefix through this table instead. When several
/// prefixes open an id, the longest wins. An id no prefix opens (and
/// no server word) reads `?`: the screen never invents a starter.
/// The maintainer edits this table (and its `docs/20` copy) when a
/// new launcher arrives.
pub const STARTED_BY_PREFIXES: &[(&str, &str)] = &[
    ("korapy-coord-", "coordinator"),
    ("korapy-hand-", "hand"),
    ("korapy-agent-", "loop"),
    ("coord-", "coordinator"),
    ("hand-", "hand"),
    ("agent-", "loop"),
];

/// The starter word for one agent: the snapshot's `started_by`
/// word when it sends a non-empty one, else the id-prefix table,
/// `?` when neither knows (including a missing id). The server word
/// is cleaned like every other cell, so a hostile value can never
/// move the cursor; an empty server word falls back to the prefix.
pub fn resolve_started_by(server: Option<&str>, id: Option<&str>) -> String {
    let word = crate::render::clean(server.unwrap_or(""));
    if !word.is_empty() {
        return word;
    }
    started_by(id).to_string()
}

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

/// The duration word for whole seconds: `45s`, `41m`, `2h05`,
/// `3d04`, then `99d+`. Under a minute reads seconds, under an hour
/// reads whole minutes, under a day reads hours with zero-padded
/// minutes, under a hundred days reads days with zero-padded hours,
/// and at and past a hundred days caps at `99d+` so the word always
/// fits the `RUNNING` column.
pub fn format_running_secs(secs: u64) -> String {
    if secs < 60 {
        format!("{secs}s")
    } else if secs < 3600 {
        format!("{}m", secs / 60)
    } else if secs < 86_400 {
        format!("{}h{:02}", secs / 3600, (secs % 3600) / 60)
    } else if secs < 100 * 86_400 {
        format!("{}d{:02}", secs / 86_400, (secs % 86_400) / 3600)
    } else {
        "99d+".to_string()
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

/// The sort order of the table: the `s` key cycles these in order
/// and `S` reverses whichever one shows (longest run first is the
/// default direction for `RUNNING`). The sort label in the bottom
/// border names the key and the direction.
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
    /// Whether `S` reversed the sort: ties still keep snapshot
    /// order, since the reverse flips the comparison, never the
    /// stability.
    pub reverse: bool,
}

/// One table row: every cell cleaned at build time, so hostile
/// titles can never move the cursor. `live` is false for the lost,
/// failed and ended rows; `ended` only for the ended ones. No `Eq`:
/// the stamps are floats, compared field by field in tests.
#[derive(Debug, Clone, PartialEq)]
pub struct AgentLine {
    /// The agent id, cleaned at build like every other cell
    /// (selection keys on this, never a row index).
    pub id: String,
    /// The ticket ref, or `no ticket` with no reading.
    pub ticket: String,
    /// The ticket's project, or `no project` with no reading.
    pub project: String,
    /// The agent role, or `role not recorded` with no reading.
    pub role: String,
    /// The starter word from [`resolve_started_by`], `?` when unknown.
    pub started_by: String,
    /// The run time in whole seconds, when both stamps read.
    pub running_secs: Option<u64>,
    /// The server's `started_at` stamp, when it sends one.
    pub started_at: Option<f64>,
    /// The server's `last_seen` stamp, when it sends one.
    pub last_seen: Option<f64>,
    /// The `RUNNING` word, `?` with no reading.
    pub running: String,
    /// The server's running-long verdict for this row (schema 13),
    /// read verbatim: the TUI never derives the verdict itself. For
    /// a live row only, true marks the `RUNNING` cell and the detail
    /// clause; on an ended, failed or lost row the stale verdict
    /// marks nothing. The header tally reads `agents_summary.long`
    /// when the snapshot carries it and falls back to counting live
    /// rows with the verdict on older schemas.
    pub long: bool,
    /// The typical run time in seconds for this project's role
    /// (schema 13), when the server sends one.
    pub typical_s: Option<f64>,
    /// The short model word.
    pub model: String,
    /// The last activity note (may be empty): the server's
    /// `activity` phrase only, never the raw `doing` word (a path
    /// or credential could ride there). Empty until the server
    /// sends the phrase; the server's missing word reads empty
    /// too, never as text.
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
                id: crate::render::clean(&row.id.clone().unwrap_or_default()),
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
                started_by: resolve_started_by(row.started_by.as_deref(), row.id.as_deref()),
                running_secs: running_secs(row.started_at, now),
                started_at: row.started_at.filter(|stamp| stamp.is_finite()),
                last_seen: row.last_seen.filter(|stamp| stamp.is_finite()),
                running: format_running(row.started_at, now),
                long: row.long.unwrap_or(false),
                typical_s: row.typical_s.filter(|stamp| stamp.is_finite()),
                model: short_model(row.model.as_deref()),
                doing: crate::render::clean(
                    row.activity
                        .as_deref()
                        .filter(|text| !text.is_empty() && *text != words::UNKNOWN_WORD)
                        .unwrap_or(""),
                ),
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
/// snapshot order, reversed or not, since the reverse flips the
/// comparison, never the stability. Rows with no reading (`?`) pin
/// last in both directions: the screen never invents a run time to
/// sort them by.
pub fn sort_lines(lines: &mut [AgentLine], sort: SortKey, reverse: bool) {
    let flip: fn(std::cmp::Ordering) -> std::cmp::Ordering = if reverse {
        std::cmp::Ordering::reverse
    } else {
        |order| order
    };
    match sort {
        SortKey::Running => {
            lines.sort_by(|a, b| match (a.running_secs, b.running_secs) {
                (None, None) => std::cmp::Ordering::Equal,
                (None, _) => std::cmp::Ordering::Greater,
                (_, None) => std::cmp::Ordering::Less,
                (Some(x), Some(y)) => flip(y.cmp(&x)),
            });
        }
        SortKey::Ticket => {
            lines.sort_by(|a, b| flip(a.ticket.cmp(&b.ticket)));
        }
        SortKey::Project => {
            lines.sort_by(|a, b| flip(a.project.cmp(&b.project)));
        }
        SortKey::Role => {
            lines.sort_by(|a, b| flip(a.role.cmp(&b.role)));
        }
    }
}

/// The status groups in screen order: the live words the server
/// sends first, then the lost and failed rows, then the ended rows.
/// A word the table never saw still groups under its own word (in
/// first-seen order after the known live words), so a new server
/// word never vanishes silently and never borrows a glyph.
fn group_order(status: &str) -> usize {
    match status {
        "running" => 0,
        "quiet" => 1,
        "lost" => 10,
        "failed" => 11,
        "ended" => 12,
        _ => 2,
    }
}

/// The visible rows in screen order: one divider group per status
/// word (live words, then lost and failed, then ended unless the
/// fold hides them), the sort applying within each group. Ties keep
/// snapshot order. Returns the rows and the ended rows the fold
/// hides; the frame draws one divider per group from the row order.
pub fn visible_lines(
    snapshot: &Snapshot,
    sort: SortKey,
    reverse: bool,
    fold_ended: bool,
) -> (Vec<AgentLine>, usize) {
    let mut lines = build_lines(snapshot);
    sort_lines(&mut lines, sort, reverse);
    let mut groups: Vec<(usize, String, Vec<AgentLine>)> = Vec::new();
    for line in lines {
        let rank = group_order(&line.status);
        let word = line.status.clone();
        match groups.iter_mut().find(|(r, w, _)| *r == rank && *w == word) {
            Some((_, _, rows)) => rows.push(line),
            None => groups.push((rank, word, vec![line])),
        }
    }
    groups.sort_by_key(|group| group.0);
    let mut out = Vec::new();
    let mut hidden = 0;
    for (_, _, rows) in groups {
        let ended = rows.first().is_some_and(|line| line.ended);
        if ended && fold_ended {
            hidden += rows.len();
            continue;
        }
        out.extend(rows);
    }
    (out, hidden)
}

/// The visible agent ids in screen order: selection keys on these, so
/// a worker and a reviewer on one ticket stay two rows.
pub fn visible_ids(
    snapshot: &Snapshot,
    sort: SortKey,
    reverse: bool,
    fold_ended: bool,
) -> Vec<String> {
    visible_lines(snapshot, sort, reverse, fold_ended)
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
    reverse: bool,
    fold_ended: bool,
) {
    let Some(doc) = snapshot else {
        *selected = None;
        return;
    };
    let ids = visible_ids(doc, sort, reverse, fold_ended);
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
    reverse: bool,
    fold_ended: bool,
    delta: isize,
) {
    let Some(doc) = snapshot else {
        return;
    };
    let ids = visible_ids(doc, sort, reverse, fold_ended);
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
    reverse: bool,
    fold_ended: bool,
    last: bool,
) {
    let Some(doc) = snapshot else {
        return;
    };
    let ids = visible_ids(doc, sort, reverse, fold_ended);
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

/// The live ticket count from the snapshot's capacity section: the
/// slots the host counts as taken, when the server sent it. The
/// slots-only header reads this when no `agents_summary` arrived.
fn capacity_live(snapshot: &Snapshot) -> Option<u64> {
    match &snapshot.capacity {
        Some(Section::Data(value)) => value
            .get("live")
            .and_then(|live| live.as_u64().or_else(|| live.as_f64().map(|n| n as u64))),
        _ => None,
    }
}

/// One number from a server tally object (`by_role`,
/// `by_project`): whole numbers read whole, integral floats read
/// floored, anything else (strings, nulls, lists) reads as no
/// reading, never as an invented zero.
fn tally_count(value: &serde_json::Value) -> Option<u64> {
    value.as_u64().or_else(|| {
        value
            .as_f64()
            .and_then(|n| (n.is_finite() && n >= 0.0 && n <= u64::MAX as f64).then_some(n as u64))
    })
}

/// The server's role counts from `agents_summary.by_role` (schema
/// 13): the total and the per-role parts, sorted by count then name.
/// `None` when the snapshot carries no usable summary (an older
/// server, or the error body the agents rows never built under), so
/// the header leaves the counts out instead of tallying the rows
/// itself. The summary covers only rows whose state is not finished,
/// so its total can sit below the rows this screen lists (failed
/// rows show, ended rows fold but count): the header reports the
/// server's accounting, never a local row count.
fn summary_roles(snapshot: &Snapshot) -> Option<(u64, Vec<(String, u64)>)> {
    let value = match &snapshot.agents_summary {
        Some(Section::Data(value)) => value,
        _ => return None,
    };
    let by_role = value.get("by_role")?.as_object()?;
    let mut parts: Vec<(String, u64)> = by_role
        .iter()
        .filter_map(|(role, count)| {
            tally_count(count).map(|count| (crate::render::clean(role), count))
        })
        .filter(|(role, _)| !role.is_empty())
        .collect();
    parts.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
    Some((parts.iter().map(|(_, count)| count).sum(), parts))
}

/// The server's per-project counts from `capacity.by_project`: the
/// only server-sent per-project tally (`agents_summary` carries
/// roles and statuses, never projects). Sorted by count then name,
/// like the roles. Empty when the snapshot carries none, so the
/// header leaves the clause out.
fn capacity_projects(snapshot: &Snapshot) -> Vec<(String, u64)> {
    let value = match &snapshot.capacity {
        Some(Section::Data(value)) => value,
        _ => return Vec::new(),
    };
    let Some(by_project) = value.get("by_project").and_then(|v| v.as_object()) else {
        return Vec::new();
    };
    let mut parts: Vec<(String, u64)> = by_project
        .iter()
        .filter_map(|(project, count)| {
            tally_count(count).map(|count| (crate::render::clean(project), count))
        })
        .filter(|(project, _)| !project.is_empty())
        .collect();
    parts.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
    parts
}

/// One count part: `7 workers` (singular for one). Multi-word words
/// read `2 role not recorded` rather than a coined plural.
fn role_part(role: &str, count: u64) -> String {
    if count == 1 || role.contains(' ') {
        format!("{count} {role}")
    } else {
        format!("{count} {role}s")
    }
}

/// Whether a row reads as running long on screen: the server's
/// verdict holds only for live rows, so a stale verdict on an
/// ended, failed or lost row never marks the run time, the spans,
/// the detail clause or the header tally. One predicate for every
/// row reader, so the mark, the spans, the detail clause and the
/// header backstop can never disagree again.
fn is_running_long(line: &AgentLine) -> bool {
    line.long && line.live
}

/// The server's running-long tally from `agents_summary.long`: the
/// count of running and quiet rows the server marked long, so the
/// header reads the tally instead of counting rows. `None` when the
/// snapshot carries no usable tally (a server without it, or the
/// error body the agents rows never built under), so the header
/// falls back to the live-row count instead of dropping the clause
/// on older schemas.
fn summary_longs(snapshot: &Snapshot) -> Option<u64> {
    match &snapshot.agents_summary {
        Some(Section::Data(value)) => value.get("long").and_then(tally_count),
        _ => None,
    }
}

/// The header counts line: `3 of 6 slots | 2 workers, 1 reviewer
/// | proj-a 1, proj-b 1`. Roles lead sorted by count then name,
/// projects follow the same order. The TUI counts nothing itself
/// except the old-schema running-long backstop below: roles come
/// from `agents_summary.by_role`, projects from
/// `capacity.by_project`, the leading total sums the role counts,
/// the running-long clause reads `agents_summary.long`, and the cap
/// reads `capacity.total_cap`. A part the snapshot does
/// not carry is simply left out: no cap reads `3 agents | ...`, no
/// summary reads the slots only (`2 of 6 slots`), and neither reads
/// just the running-long clause (or nothing at all). The clause
/// reads `agents_summary.long`, which the server counts over running
/// and quiet rows only: a live row the server marks running-long
/// appends `▲ 2 running long` (`^` under `--ascii`); an ended,
/// failed or lost row never joins it, and with no running-long row
/// the line carries no such clause. A snapshot from a server without
/// the tally falls back to counting live rows the server marks
/// running-long.
pub fn header_line(snapshot: &Snapshot, ascii: bool) -> String {
    let roles = summary_roles(snapshot);
    let cap = host_cap(snapshot);
    let mut parts: Vec<String> = Vec::new();
    match (&roles, cap) {
        (Some((total, _)), Some(cap)) => parts.push(format!("{total} of {cap} slots")),
        (Some((total, _)), None) => {
            if *total == 1 {
                parts.push("1 agent".to_string());
            } else {
                parts.push(format!("{total} agents"));
            }
        }
        (None, Some(cap)) => match capacity_live(snapshot) {
            Some(live) => parts.push(format!("{live} of {cap} slots")),
            None => parts.push(format!("of {cap} slots")),
        },
        (None, None) => {}
    }
    if let Some((_, role_parts)) = &roles {
        if !role_parts.is_empty() {
            parts.push(
                role_parts
                    .iter()
                    .map(|(role, count)| role_part(role, *count))
                    .collect::<Vec<_>>()
                    .join(", "),
            );
        }
        let projects = capacity_projects(snapshot);
        if !projects.is_empty() {
            parts.push(
                projects
                    .iter()
                    .map(|(project, count)| format!("{project} {count}"))
                    .collect::<Vec<_>>()
                    .join(", "),
            );
        }
    }
    let longs = match summary_longs(snapshot) {
        Some(longs) => longs as usize,
        None => build_lines(snapshot)
            .iter()
            .filter(|line| is_running_long(line))
            .count(),
    };
    if longs > 0 {
        let mark = if ascii { "^" } else { "▲" };
        parts.push(format!("{mark} {longs} running long"));
    }
    parts.join(" | ")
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
    /// The starter word from [`resolve_started_by`].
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

    /// The lowercase head word for `--plain`: the coordinator's
    /// printout word for this column, from the one head list.
    fn plain_head(self) -> &'static str {
        match self {
            ColumnId::Ticket => PLAIN_HEADS[0],
            ColumnId::Project => PLAIN_HEADS[1],
            ColumnId::Role => PLAIN_HEADS[2],
            ColumnId::StartedBy => PLAIN_HEADS[3],
            ColumnId::Running => PLAIN_HEADS[4],
            ColumnId::Model => PLAIN_HEADS[5],
            ColumnId::Doing => PLAIN_HEADS[6],
            ColumnId::Title => PLAIN_HEADS[7],
        }
    }

    /// The fixed width contract of one column: `DOING` and `TITLE`
    /// share the spare columns, everything else holds its width.
    /// `shrink` keeps the drop story: `MODEL` yields first.
    fn spec(self) -> table::Column {
        match self {
            ColumnId::Ticket => table::Column {
                header: self.header().to_string(),
                size: Size::Min(8),
                align: Align::Left,
                cut: Cut::Left,
                shrink: 5,
            },
            ColumnId::Project => table::Column {
                header: self.header().to_string(),
                size: Size::Min(10),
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
                size: Size::Fixed(12),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 1,
            },
            ColumnId::Doing => table::Column {
                header: self.header().to_string(),
                size: Size::Flex { min: 14, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 2,
            },
            ColumnId::Title => table::Column {
                header: self.header().to_string(),
                size: Size::Flex { min: 20, weight: 2 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 8,
            },
        }
    }

    /// The long-runner mark for one row: the design's `▲` (`^`
    /// under `--ascii`, the warning glyph's pair) for a live row
    /// the server marks running-long, else no mark. The mark plus
    /// at most five duration characters fits the fixed `RUNNING`
    /// column.
    fn long_mark(line: &AgentLine, ascii: bool) -> &'static str {
        if !is_running_long(line) {
            return "";
        }
        // The warning glyph's pair, pinned beside it by the test
        // below, so the mark never drifts from the table.
        debug_assert_eq!(
            glyphs::glyph("warning").map(|g| (g.unicode, g.ascii)),
            Some(('▲', '^'))
        );
        if ascii {
            "^ "
        } else {
            "▲ "
        }
    }

    /// The cell text of one row for this column. Dead and ended rows
    /// carry the glyph and word Home uses in front of the title, so
    /// the mark is never cut away with a narrowed ticket. A row with
    /// no doing reads the empty marker (`·`, `-` under `--ascii`),
    /// never a blank the eye skips. A running-long row prefixes its
    /// run time with the long mark, never a derived verdict.
    fn cell(self, line: &AgentLine, ascii: bool) -> String {
        match self {
            ColumnId::Ticket => line.ticket.clone(),
            ColumnId::Project => line.project.clone(),
            ColumnId::Role => line.role.clone(),
            ColumnId::StartedBy => line.started_by.clone(),
            ColumnId::Running => format!("{}{}", Self::long_mark(line, ascii), line.running),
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

    /// The toned runs for one row cell: every cell reads the text
    /// tier, except the running-long mark (warn) and the dead-row
    /// glyph prefix (the row's status tone, dim for ended rows).
    /// Whitespace gaps join the runs they separate and paint no
    /// tone of their own, so the mark and the prefix end where the
    /// gap starts. The `TICKET` cell stays single-tone: a left cut
    /// keeps the tail, whose segments no longer align.
    fn segments(self, line: &AgentLine, ascii: bool) -> Vec<CellSeg> {
        match self {
            ColumnId::Running if is_running_long(line) => vec![
                CellSeg::plain(
                    Self::long_mark(line, ascii).trim_end().to_string(),
                    Tone::Warn,
                ),
                CellSeg::plain(format!(" {}", line.running), Tone::Text),
            ],
            ColumnId::Title if !line.live => vec![
                CellSeg::plain(
                    glyphs::cell(&line.status, ascii),
                    crate::theme::tone_for_status(&line.status),
                ),
                CellSeg::plain(format!(" {}", line.title), Tone::Text),
            ],
            _ => vec![CellSeg::plain(self.cell(line, ascii), Tone::Text)],
        }
    }
}

/// The tone span for one group divider's glyph: the mark reads the
/// group's tone (ok for a running group, err for lost and failed,
/// dim for idle), the word and the count stay neutral. A word with
/// no glyph carries no span. `offset` is the display column where
/// the divider text starts.
fn divider_glyph_span(status: &str, offset: usize, ascii: bool) -> Vec<ToneSpan> {
    let Some(glyph) = glyphs::glyph(status) else {
        return Vec::new();
    };
    let mark = if ascii {
        glyph.ascii.to_string()
    } else {
        glyph.unicode.to_string()
    };
    let width = table::display_width(&mark);
    ToneSpan::of(
        offset,
        offset + width,
        crate::theme::tone_for_status(status),
    )
    .into_iter()
    .collect()
}

/// The columns the table shows at a width: all eight at 132 and
/// up, then one drops per step (`MODEL`, `DOING`, `STARTED BY`,
/// `PROJECT`), keeping `TICKET`, `ROLE`, `RUNNING` and `TITLE` down
/// to 60 columns.
pub fn visible_columns(width: usize) -> Vec<ColumnId> {
    use ColumnId::*;
    let mut cols = vec![
        Ticket, Project, Role, StartedBy, Running, Model, Doing, Title,
    ];
    if width < 132 {
        cols.retain(|c| *c != Model);
    }
    if width < 100 {
        cols.retain(|c| *c != Doing);
    }
    if width < 86 {
        cols.retain(|c| *c != StartedBy);
    }
    if width < 72 {
        cols.retain(|c| *c != Project);
    }
    cols
}

/// The columns the table shows for these rows: the width story
/// above, minus a column the snapshot does not carry. `STARTED BY`
/// and `DOING` appear only when at least one row carries the field:
/// every starter unknown, or every activity note empty, drops the
/// whole column instead of printing `?` or `·` under every row.
pub fn shown_columns(width: usize, lines: &[AgentLine]) -> Vec<ColumnId> {
    let mut cols = visible_columns(width);
    if !lines.is_empty() && lines.iter().all(|line| line.started_by == "?") {
        cols.retain(|c| *c != ColumnId::StartedBy);
    }
    if !lines.is_empty() && lines.iter().all(|line| line.doing.is_empty()) {
        cols.retain(|c| *c != ColumnId::Doing);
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
    /// One tone per line, parallel to `lines`: the base the gaps
    /// read. Row and divider lines read neutral here; the glyph and
    /// the long mark ride along as spans below, so the selection
    /// bar reverses a neutral row with the glyph keeping its hue.
    pub tones: Vec<Tone>,
    /// The tone spans per line, parallel to `lines`: empty for every
    /// line but agent rows and group dividers.
    pub spans: Vec<Vec<ToneSpan>>,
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

/// One body row before flattening: its display lines, the tone
/// spans each line carries and its agent id. Divider blocks carry
/// no id, so the overflow count names hidden agents, never hidden
/// rules.
#[derive(Clone)]
struct RowBlock {
    lines: Vec<String>,
    spans: Vec<Vec<ToneSpan>>,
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

/// The agent rows in a window: divider blocks carry no agent id, so
/// the `N more` overflow count names hidden agents, never dividers
/// (a short terminal hiding two groups reports the hidden rows, not
/// the hidden rules).
fn agent_row_count(blocks: &[RowBlock]) -> usize {
    blocks.iter().filter(|block| !block.id.is_empty()).count()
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

/// The sort label for the bottom border: the cycled column header
/// plus the direction, so the sort state reads in the frame and `S`
/// inverts it.
fn sort_label(sort: SortKey, reverse: bool) -> String {
    if reverse {
        format!("sort: {} (reversed)", sort.header_word())
    } else {
        format!("sort: {}", sort.header_word())
    }
}

/// One divider line: the group glyph and word Home uses plus the
/// group count (`● running (2)`). A word with no glyph renders bare
/// (`mystery (1)`), never borrowing another group's mark.
fn divider_text(status: &str, count: usize, ascii: bool) -> String {
    let cleaned = crate::render::clean(status);
    match glyphs::glyph(status) {
        Some(g) => {
            let mark = if ascii { g.ascii } else { g.unicode };
            format!("{mark} {cleaned} ({count})")
        }
        None => format!("{cleaned} ({count})"),
    }
}

/// The fixed detail line at the foot of the table, for the selected
/// row. A live row names what it is doing, its model and its id; a
/// live row the server marks running-long leads with why
/// (`why running long: <project> <roles> typically take <dur>`,
/// the typical time only when the server sends one). A lost, failed
/// or ended row names its status word and when it was last seen
/// (from the snapshot's own clock, `?` with no reading). The
/// running-long clause reads only for a live row the server marks
/// long, so it stays out on older schemas and off ended, failed
/// and lost rows.
pub fn detail_line(selected: Option<&AgentLine>, now: Option<f64>, ascii: bool) -> Option<String> {
    let line = selected?;
    if line.live {
        let doing = if line.doing.is_empty() {
            if ascii { "-" } else { "·" }.to_string()
        } else {
            line.doing.clone()
        };
        let mut out = String::new();
        if is_running_long(line) {
            out.push_str("why running long");
            if let Some(typical) = line.typical_s.filter(|t| t.is_finite() && *t >= 0.0) {
                let roles = if line.role.contains(' ') {
                    line.role.clone()
                } else {
                    format!("{}s", line.role)
                };
                out.push_str(&format!(
                    ": {} {roles} typically take {}",
                    line.project,
                    format_running_secs(typical as u64)
                ));
            }
            out.push_str("   ");
        }
        out.push_str(&format!(
            "doing {}   model {}   id {}",
            doing, line.model, line.id
        ));
        Some(out)
    } else {
        let seen = match (line_status_seen(line), now) {
            (Some(seen_at), Some(now)) if seen_at.is_finite() && now.is_finite() => {
                format_running_secs((now - seen_at).max(0.0) as u64)
            }
            _ => "?".to_string(),
        };
        Some(format!(
            "{}, last seen {seen}",
            glyphs::cell(&line.status, ascii)
        ))
    }
}

/// The last-seen stamp of one row: the server's `last_seen` when it
/// sends one, else the row's start.
fn line_status_seen(line: &AgentLine) -> Option<f64> {
    line.last_seen.or(line.started_at)
}

/// One `Next starts` line from the plan: what starts and on which
/// ticket, plus what it waits on when the server names it. Empty
/// items stay out, so a bare plan never prints a blank line.
pub(crate) fn next_starts_lines(snapshot: &Snapshot) -> Vec<String> {
    let items = match &snapshot.plan {
        Some(plan) => match &plan.next {
            Some(crate::model::ListOrUnknown::Items(items)) => items.clone(),
            _ => Vec::new(),
        },
        None => Vec::new(),
    };
    items
        .iter()
        .filter_map(|item| {
            let mut main = vec![];
            if let Some(what) = item.what.as_deref().map(crate::render::clean) {
                if !what.is_empty() {
                    main.push(what);
                }
            }
            if let Some(ticket) = item.ticket.as_deref().map(crate::render::clean) {
                if !ticket.is_empty() {
                    main.push(ticket);
                }
            }
            if main.is_empty() {
                return None;
            }
            let mut out = main.join(" ");
            if let Some(waits) = item.waits.as_deref().map(crate::render::clean) {
                if !waits.is_empty() {
                    out.push_str(&format!(" ({waits})"));
                }
            }
            Some(out)
        })
        .collect()
}

/// Lay out the Agents screen. `reserved` counts the rows the frame
/// does not own (the prompt, the go-to candidates and the hint bar),
/// so the body windows against the rows it really has; `--plain`
/// passes no reservation and an unbounded height. `peek_state`
/// carries the peek pane (closed while the pane is closed): its tail
/// window draws below the table on wide, tall screens only.
/// `is_saved` marks the table
/// title with the saved mark, like every Home pane title carries on
/// a saved copy, so the table never passes for live state; the mark
/// rides the title into the border (which truncates a long title in
/// place), so the box geometry never moves.
#[allow(clippy::too_many_arguments)]
pub fn agents_frame(
    sort: SortKey,
    reverse: bool,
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
    peek_state: &crate::peek::PeekState,
    is_saved: bool,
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
            spans: vec![Vec::new(); lines.len()],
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
            spans: vec![Vec::new(); lines.len()],
            lines,
            tones,
            selected: None,
            highlight: highlight.to_string(),
            header_row: None,
        };
    };
    let agents_ok = matches!(&doc.agents, Some(Section::Data(_)));
    let counts = if agents_ok {
        header_line(doc, ascii)
    } else {
        words::AGENTS_FAILED.to_string()
    };
    lines.push(counts);
    tones.push(Tone::Text);
    let (rows, hidden) = if agents_ok {
        visible_lines(doc, sort, reverse, fold_ended)
    } else {
        (Vec::new(), 0)
    };
    if agents_ok && rows.is_empty() && hidden == 0 {
        lines.push(words::NO_AGENTS_RUNNING.to_string());
        tones.push(Tone::Text);
        for start in next_starts_lines(doc) {
            lines.push(start);
            tones.push(Tone::Text);
        }
        lines.push(hint);
        tones.push(Tone::Text);
        return AgentsFrame {
            spans: vec![Vec::new(); lines.len()],
            lines,
            tones,
            selected: None,
            highlight: highlight.to_string(),
            header_row: None,
        };
    }
    let now = doc.fleet_header.as_ref().and_then(|h| h.now);
    let detail = detail_line(
        selected.and_then(|id| rows.iter().find(|line| line.id == id)),
        now,
        ascii,
    )
    .map(|detail| crate::table::truncate(&detail, width_usize, Cut::Right, ascii));
    let chrome = 1 + 1 + if narrow { 1 } else { 4 } + usize::from(detail.is_some());
    let cap = (height as usize).saturating_sub(chrome + reserved as usize);
    // The spans ride alongside the lines from here: every push to
    // `lines` and `tones` below pushes the line's spans too, so the
    // three stay parallel without a second pass.
    let mut spans: Vec<Vec<ToneSpan>> = vec![Vec::new(); lines.len()];
    if narrow {
        lines.push(crate::home::focus_rule(width_usize, ascii));
        tones.push(Tone::Text);
        spans.push(Vec::new());
        let mut blocks: Vec<RowBlock> = Vec::new();
        let mut group = String::new();
        for line in &rows {
            if line.status != group {
                group = line.status.clone();
                let count = rows.iter().filter(|row| row.status == group).count();
                blocks.push(RowBlock {
                    lines: vec![divider_text(&group, count, ascii)],
                    spans: vec![divider_glyph_span(&group, 0, ascii)],
                    id: String::new(),
                });
            }
            // The first line reads neutral with only the long mark
            // in warn; the dead-row title prefix below reads the
            // row's status tone (dim for ended rows).
            let mark = ColumnId::long_mark(line, ascii);
            let first = format!("{} {} {}{}", line.ticket, line.role, mark, line.running);
            let mut first_spans = Vec::new();
            if is_running_long(line) {
                // The gap after the mark paints no tone of its own.
                let start =
                    table::display_width(&line.ticket) + 1 + table::display_width(&line.role) + 1;
                first_spans.extend(ToneSpan::of(
                    start,
                    start + table::display_width(mark.trim_end()),
                    Tone::Warn,
                ));
            }
            let prefix = if line.live {
                String::new()
            } else {
                glyphs::cell(&line.status, ascii)
            };
            let title = if line.live {
                line.title.clone()
            } else {
                format!("{prefix} {}", line.title)
            };
            let mut title_spans = Vec::new();
            if !line.live {
                title_spans.extend(ToneSpan::of(
                    4,
                    4 + table::display_width(&prefix),
                    crate::theme::tone_for_status(&line.status),
                ));
            }
            blocks.push(RowBlock {
                lines: vec![first, format!("    {title}")],
                spans: vec![first_spans, title_spans],
                id: line.id.clone(),
            });
        }
        let cursor = selected.and_then(|id| blocks.iter().position(|b| b.id == id));
        let shown = window_blocks(&blocks, cursor, cap, 2);
        let more = agent_row_count(&blocks).saturating_sub(agent_row_count(&shown));
        let mut selected_at = None;
        for block in &shown {
            if !block.id.is_empty()
                && selected.is_some_and(|id| block.id == id)
                && selected_at.is_none()
            {
                selected_at = Some(lines.len());
            }
            for (line, line_spans) in block.lines.iter().zip(block.spans.iter()) {
                lines.push(line.clone());
                tones.push(Tone::Text);
                spans.push(line_spans.clone());
            }
        }
        if fold_ended && hidden > 0 {
            lines.push(folded_label(hidden, ascii));
            tones.push(Tone::Idle);
            spans.push(Vec::new());
        }
        if more > 0 {
            lines.push(format!("{more} more"));
            tones.push(Tone::Text);
            spans.push(Vec::new());
        }
        lines.push(sort_label(sort, reverse));
        tones.push(Tone::Text);
        spans.push(Vec::new());
        if let Some(detail) = detail {
            lines.push(detail);
            tones.push(Tone::Text);
            spans.push(Vec::new());
        }
        lines.push(hint);
        tones.push(Tone::Text);
        spans.push(Vec::new());
        return AgentsFrame {
            lines,
            tones,
            spans,
            selected: selected_at,
            highlight: highlight.to_string(),
            header_row: None,
        };
    }
    let cols = shown_columns(width_usize, &rows);
    let specs: Vec<table::Column> = cols.iter().map(|c| c.spec()).collect();
    let widths = table::fit_columns(&specs, width_usize);
    let aligns: Vec<Align> = specs.iter().map(|c| c.align).collect();
    let cuts: Vec<Cut> = specs.iter().map(|c| c.cut).collect();
    let headers: Vec<&str> = cols.iter().map(|c| c.header()).collect();
    // A saved copy marks the table title like every Home pane
    // title does, so the rows read as a saved reading; the mark is
    // ASCII-clean, so one form serves both glyph sets.
    let table_title = if is_saved {
        format!(
            "{} ({}) ({})",
            words::AGENTS_SCREEN_TITLE,
            rows.len(),
            words::SAVED_MARK
        )
    } else {
        format!("{} ({})", words::AGENTS_SCREEN_TITLE, rows.len())
    };
    // The title's own range reads as plain text like every Home
    // title does through its own tone.
    let (top, _) = table::top_border(&table_title, &widths, false, ascii);
    lines.push(top);
    tones.push(Tone::Text);
    spans.push(Vec::new());
    lines.push(table::header_row(&headers, &widths, &aligns, ascii));
    tones.push(Tone::Text);
    spans.push(Vec::new());
    let header_row = Some(lines.len() - 1);
    lines.push(table::underline(&widths, true, ascii));
    tones.push(Tone::Text);
    spans.push(Vec::new());
    let mut blocks: Vec<RowBlock> = Vec::new();
    let mut group = String::new();
    for line in &rows {
        if line.status != group {
            group = line.status.clone();
            let count = rows.iter().filter(|row| row.status == group).count();
            blocks.push(RowBlock {
                lines: vec![divider_line(
                    &divider_text(&group, count, ascii),
                    &widths,
                    ascii,
                )],
                // The divider edge and padding put the glyph at
                // display column 2, like every table body row.
                spans: vec![divider_glyph_span(&group, 2, ascii)],
                id: String::new(),
            });
        }
        // The row fits through the shared span writer: only the
        // long mark and the dead-row prefix keep a tone, every
        // other cell reads the text tier.
        let cells: Vec<Vec<CellSeg>> = cols.iter().map(|c| c.segments(line, ascii)).collect();
        let (text, row_spans) = table::body_row_spans(&cells, &widths, &aligns, &cuts, ascii);
        blocks.push(RowBlock {
            lines: vec![text],
            spans: vec![row_spans],
            id: line.id.clone(),
        });
    }
    let cursor = selected.and_then(|id| blocks.iter().position(|b| b.id == id));
    let shown = window_blocks(&blocks, cursor, cap, 1);
    let more = agent_row_count(&blocks).saturating_sub(agent_row_count(&shown));
    let mut selected_at = None;
    for block in &shown {
        if !block.id.is_empty()
            && selected.is_some_and(|id| block.id == id)
            && selected_at.is_none()
        {
            selected_at = Some(lines.len());
        }
        lines.push(block.lines[0].clone());
        tones.push(Tone::Text);
        spans.push(block.spans[0].clone());
    }
    // The sort label opens the border and the folded line closes
    // it: each reads from its own end, so the folded count and the
    // sort state never cut each other, whatever the table width.
    // `N more` rides with the sort, away from the folded count.
    let mut first = sort_label(sort, reverse);
    if more > 0 {
        first.push_str(&format!("  {more} more"));
    }
    let mut labels = vec![String::new(); widths.len()];
    labels[0] = first;
    if fold_ended && hidden > 0 {
        let last = labels.len() - 1;
        labels[last] = folded_label(hidden, ascii);
    }
    let refs: Vec<&str> = labels.iter().map(String::as_str).collect();
    let (bottom, _) = table::bottom_border(&refs, &widths, false, ascii);
    lines.push(bottom);
    tones.push(Tone::Text);
    spans.push(Vec::new());
    if let Some(detail) = detail.as_deref() {
        lines.push(detail.to_string());
        tones.push(Tone::Text);
        spans.push(Vec::new());
    }
    // The peek windowed into the rows left under the table: the
    // tail, never the oldest entries, through the same window the
    // agent view reads, so the two surfaces never disagree.
    if width_usize >= 120 && (height as usize) >= 40 && peek_state.open {
        let used: usize = shown.iter().map(|block| block.lines.len()).sum::<usize>()
            + usize::from(detail.is_some())
            + 1;
        let leftover = cap.saturating_sub(used);
        for peek_row in
            crate::peek::render_windowed_rows(peek_state, snapshot, width_usize, ascii, leftover)
        {
            lines.push(crate::peek::row_text(&peek_row));
            tones.push(Tone::Text);
            spans.push(crate::peek::measure_row(&peek_row));
        }
    }
    lines.push(hint);
    tones.push(Tone::Text);
    spans.push(Vec::new());
    AgentsFrame {
        lines,
        tones,
        spans,
        selected: selected_at,
        highlight: highlight.to_string(),
        header_row,
    }
}

/// One full-width divider row inside the box edges: the group word
/// padded out to the content columns, so dividers line up with the
/// body rows above and below them.
fn divider_line(text: &str, widths: &[usize], ascii: bool) -> String {
    let edge = if ascii { '|' } else { '│' };
    let content: usize = widths.iter().sum::<usize>() + 3 * widths.len().saturating_sub(1);
    let mut out = String::new();
    out.push(edge);
    out.push(' ');
    out.push_str(&table::pad_to(
        &table::truncate(text, content, Cut::Right, ascii),
        content,
    ));
    out.push(' ');
    out.push(edge);
    out
}

/// The lowercase heads for `--plain agents`: the coordinator's
/// printout words, so the one-shot print pastes into a chat.
/// The lowercase head words for `--plain agents`, in column order:
/// the coordinator's printout words, padded to the widest cell like
/// every row.
pub const PLAIN_HEADS: [&str; 8] = [
    "ticket",
    "project",
    "role",
    "started by",
    "running",
    "model",
    "doing",
    "title",
];

/// The Agents screen lines for `--plain`: the title words Home
/// uses, the same header counts line, the lowercase heads and one
/// uncut line per row in the screen's groups (live, then lost and
/// failed, then ended), so the print pastes into a chat or a terminal
/// without the full-screen UI. Columns pad to the widest cell by
/// display width (never `chars().count()`, so CJK titles keep the
/// grid), titles never cut, and no line carries trailing blanks:
/// every row is one blank-free line. Ended rows always print: a
/// one-shot print names no keys, so it can offer no `za` to unfold
/// with. With no agents the print names that plus the `Next starts`
/// lines, like the screen does. The footer sentence rides below when
/// the read is not live, exactly like the Home print. `▲` becomes
/// `^` under `--ascii`, like every other glyph mirror.
pub fn agents_plain_lines(
    sort: SortKey,
    reverse: bool,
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
    lines.push(header_line(doc, ascii));
    let (rows, _) = visible_lines(doc, sort, reverse, false);
    if rows.is_empty() {
        lines.push(words::NO_AGENTS_RUNNING.to_string());
        lines.extend(next_starts_lines(doc));
        return lines;
    }
    let cols = shown_columns(usize::MAX, &rows);
    let heads: Vec<String> = cols.iter().map(|c| c.plain_head().to_string()).collect();
    let cells: Vec<Vec<String>> = rows
        .iter()
        .map(|line| cols.iter().map(|c| c.cell(line, ascii)).collect())
        .collect();
    let mut widths = vec![0usize; cols.len()];
    for (index, head) in heads.iter().enumerate() {
        widths[index] = widths[index].max(crate::table::display_width(head));
    }
    for row_cells in &cells {
        for (index, cell) in row_cells.iter().enumerate() {
            widths[index] = widths[index].max(crate::table::display_width(cell));
        }
    }
    lines.push(join_plain_row(&heads, &widths));
    let mut group = String::new();
    for (row, row_cells) in rows.iter().zip(cells.iter()) {
        if row.status != group {
            group = row.status.clone();
            let count = rows.iter().filter(|other| other.status == group).count();
            lines.push(divider_text(&group, count, ascii));
        }
        lines.push(join_plain_row(row_cells, &widths));
    }
    lines
}

/// One `--plain agents` row: every column but the last padded to its
/// widest cell, single spaces between, no trailing blanks. The last
/// column (the title) rides unpadded so a long or CJK title never
/// trails spaces and the line stays one blank-free row.
fn join_plain_row(cells: &[String], widths: &[usize]) -> String {
    let mut out = String::new();
    for (index, cell) in cells.iter().enumerate() {
        if index > 0 {
            out.push(' ');
        }
        if index + 1 < cells.len() {
            out.push_str(&crate::table::pad_to(cell, widths[index]));
        } else {
            out.push_str(cell);
        }
    }
    out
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
            activity: Some("working".to_string()),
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
    fn the_server_starter_word_wins_over_the_id_prefix() {
        // A hand launch under a loop-shaped id still reads hand:
        // the snapshot's word is authoritative, the prefix only a
        // fallback for older schemas.
        assert_eq!(
            resolve_started_by(Some("hand"), Some("agent-a9")),
            "hand".to_string()
        );
        assert_eq!(
            resolve_started_by(Some("coordinator"), Some("mystery-9")),
            "coordinator".to_string()
        );
    }

    #[test]
    fn an_empty_server_starter_falls_back_to_the_prefix() {
        assert_eq!(
            resolve_started_by(Some(""), Some("agent-a9")),
            "loop".to_string()
        );
        assert_eq!(
            resolve_started_by(None, Some("coord-7")),
            "coordinator".to_string()
        );
        assert_eq!(resolve_started_by(None, Some("mystery-9")), "?".to_string());
        assert_eq!(resolve_started_by(None, None), "?".to_string());
    }

    #[test]
    fn a_hostile_server_starter_rides_through_clean() {
        assert_eq!(
            resolve_started_by(Some("hand\x1b[2J"), Some("mystery-9")),
            "hand".to_string()
        );
    }

    #[test]
    fn built_lines_carry_the_server_starter_word() {
        let mut hand_row = full_row(
            "agent-a9", "proj-a", "repo-a", 41, "worker", "running", 100.0, "Work",
        );
        hand_row.started_by = Some("hand".to_string());
        let doc = doc_with(vec![hand_row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].started_by, "hand".to_string());
    }

    #[test]
    fn the_header_reads_the_server_summary_never_the_listed_rows() {
        // The summary covers only rows whose state is not finished,
        // while the screen lists finished rows too: the header
        // reports the server's accounting even when it sits below
        // the rows on screen, and the TUI tallies nothing itself.
        let mut doc = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
                ),
            ],
            1000.0,
        );
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"reviewer": 3, "worker": 1},
            "by_status": {"running": 4},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 4,
            "by_project": {"proj-a": 3, "proj-b": 1},
        })));
        assert_eq!(
            header_line(&doc, false),
            "4 of 10 slots | 3 reviewers, 1 worker | proj-a 3, proj-b 1"
        );
    }

    #[test]
    fn the_header_without_a_summary_reads_slots_only() {
        // An older server sends no `agents_summary`: the header
        // leaves the role and project counts out (no local tally of
        // the listed rows) and keeps the slots part from capacity.
        let mut doc = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-b", "repo-b", 2, "reviewer", "running", 100.0, "B",
                ),
            ],
            1000.0,
        );
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 2,
            "by_project": {"proj-a": 1, "proj-b": 1},
        })));
        assert_eq!(header_line(&doc, false), "2 of 10 slots");
    }

    #[test]
    fn the_header_without_a_summary_or_a_cap_reads_empty() {
        // Neither tally nor slots to read: the counts line stays
        // empty rather than inventing a local count.
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        assert_eq!(header_line(&doc, false), "");
    }

    #[test]
    fn the_header_treats_a_summary_error_like_no_summary() {
        // The summary mirrors the agents error body when the rows
        // never built: an error summary leaves the counts out.
        let mut doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        doc.agents_summary = Some(Section::Error {
            error: Some("registry gone".to_string()),
        });
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 1,
        })));
        assert_eq!(header_line(&doc, false), "1 of 10 slots");
    }

    #[test]
    fn the_header_without_a_cap_reads_agents_not_slots() {
        // The slots part needs the cap: a summary with no capacity
        // reads the server counts without it, and the project clause
        // drops with the `by_project` it reads.
        let mut doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 1},
        })));
        assert_eq!(header_line(&doc, false), "1 agent | 1 worker");
    }

    #[test]
    fn the_header_leaves_out_tally_parts_the_snapshot_does_not_carry() {
        // A part the snapshot does not carry is simply left out: no
        // `by_project` drops the project clause, and a non-numeric
        // tally never reads as an invented zero.
        let mut doc = doc_with(Vec::new(), 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 2, "reviewer": "many"},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({"total_cap": 6})));
        assert_eq!(header_line(&doc, false), "2 of 6 slots | 2 workers");
    }

    #[test]
    fn the_header_cleans_hostile_tally_words() {
        // Tally keys are server-sent words: an escape, a newline or
        // a bidi control in a role or project key is cleaned before
        // it reaches the header (and `--plain agents`), never
        // printed raw.
        let mut doc = doc_with(Vec::new(), 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"work\u{202E}er": 2, "ok": 1},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 6,
            "by_project": {"pro\nject": 2, "o\x1bk": 1},
        })));
        let header = header_line(&doc, false);
        assert_eq!(header, "3 of 6 slots | 2 workers, 1 ok | project 2, ok 1");
        assert!(!header.chars().any(|c| c.is_control()));
    }

    #[test]
    fn a_hostile_agent_id_is_cleaned_at_build() {
        // The id prints raw in the detail line: a newline or escape
        // in a server-sent id is cleaned at build, so the detail
        // stays one row and the frame math holds.
        let hostile = full_row(
            "agent-\n1\x1b[2J",
            "proj-a",
            "repo-a",
            1,
            "worker",
            "running",
            100.0,
            "A",
        );
        let doc = doc_with(vec![hostile], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].id, "agent-1");
        assert!(!rows[0].id.chars().any(|c| c.is_control()));
        let detail = detail_line(Some(&rows[0]), Some(1000.0), false).unwrap();
        assert!(!detail.contains('\n'));
        assert!(!detail.chars().any(|c| c.is_control()));
    }

    #[test]
    fn the_duration_formatter_pins_the_ticket_values() {
        assert_eq!(format_running_secs(0), "0s");
        assert_eq!(format_running_secs(45), "45s");
        assert_eq!(format_running_secs(59), "59s");
        assert_eq!(format_running_secs(61), "1m");
        assert_eq!(format_running_secs(41 * 60), "41m");
        assert_eq!(format_running_secs(59 * 60), "59m");
        assert_eq!(format_running_secs(2 * 3600 + 5 * 60), "2h05");
        assert_eq!(format_running_secs(3 * 86_400 + 4 * 3600), "3d04");
    }

    #[test]
    fn the_duration_formatter_pins_its_boundaries() {
        assert_eq!(format_running_secs(60), "1m");
        assert_eq!(format_running_secs(3599), "59m");
        assert_eq!(format_running_secs(3600), "1h00");
        assert_eq!(format_running_secs(23 * 3600 + 59 * 60), "23h59");
        assert_eq!(format_running_secs(47 * 3600 + 59 * 60), "1d23");
        assert_eq!(format_running_secs(86_400 - 1), "23h59");
        assert_eq!(format_running_secs(86_400), "1d00");
        assert_eq!(format_running_secs(2 * 86_400), "2d00");
        assert_eq!(format_running_secs(2 * 86_400 + 3600), "2d01");
        assert_eq!(format_running_secs(99 * 86_400 + 23 * 3600), "99d23");
        assert_eq!(format_running_secs(100 * 86_400), "99d+");
        assert_eq!(format_running_secs(365 * 86_400), "99d+");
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
        assert_eq!(visible_columns(132), all);
        assert_eq!(
            visible_columns(120),
            vec![Ticket, Project, Role, StartedBy, Running, Doing, Title]
        );
        assert_eq!(
            visible_columns(100),
            vec![Ticket, Project, Role, StartedBy, Running, Doing, Title]
        );
        assert_eq!(
            visible_columns(80),
            vec![Ticket, Project, Role, Running, Title]
        );
        assert_eq!(
            visible_columns(72),
            vec![Ticket, Project, Role, Running, Title]
        );
        assert_eq!(visible_columns(60), vec![Ticket, Role, Running, Title]);
        assert_eq!(visible_columns(40), vec![Ticket, Role, Running, Title]);
    }

    #[test]
    fn columns_drop_exactly_on_the_thresholds() {
        assert!(visible_columns(132).contains(&ColumnId::Model));
        assert!(!visible_columns(131).contains(&ColumnId::Model));
        assert!(visible_columns(100).contains(&ColumnId::Doing));
        assert!(!visible_columns(99).contains(&ColumnId::Doing));
        assert!(visible_columns(86).contains(&ColumnId::StartedBy));
        assert!(!visible_columns(85).contains(&ColumnId::StartedBy));
        assert!(visible_columns(72).contains(&ColumnId::Project));
        assert!(!visible_columns(71).contains(&ColumnId::Project));
        assert!(two_line(59));
        assert!(!two_line(60));
    }

    #[test]
    fn unknown_fields_hide_their_whole_column() {
        let mut known = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        known.activity = Some("working".to_string());
        let doc = doc_with(vec![known], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert!(shown_columns(140, &rows).contains(&ColumnId::StartedBy));
        assert!(shown_columns(140, &rows).contains(&ColumnId::Doing));
        let mut strange = full_row(
            "mystery-9",
            "proj-a",
            "repo-a",
            1,
            "worker",
            "running",
            100.0,
            "A",
        );
        strange.activity = Some(String::new());
        let hidden = doc_with(vec![strange], 1000.0);
        let (rows, _) = visible_lines(&hidden, SortKey::Running, false, true);
        assert!(!shown_columns(140, &rows).contains(&ColumnId::StartedBy));
        assert!(!shown_columns(140, &rows).contains(&ColumnId::Doing));
        assert!(shown_columns(140, &[]).contains(&ColumnId::StartedBy));
    }

    #[test]
    fn doing_never_renders_only_the_activity_phrase_does() {
        // The `doing` word can hold a path, so the table never
        // renders it: with no `activity` the row reads empty (the
        // cell marker, and no DOING column when every row is so).
        let mut row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        row.doing = Some("/tmp/work/repo-a".to_string());
        row.activity = Some("fresh activity".to_string());
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows[0].doing, "fresh activity");
        let mut row = full_row(
            "agent-2", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
        );
        row.doing = Some("/tmp/work/repo-a".to_string());
        row.activity = None;
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows[0].doing, "", "a path in doing never reaches the row");
        assert!(
            !shown_columns(140, &rows).contains(&ColumnId::Doing),
            "no activity anywhere hides the DOING column, got {:?}",
            shown_columns(140, &rows)
        );
    }

    #[test]
    fn the_missing_activity_word_reads_empty_on_the_table() {
        // Ticket 1790: a just-started agent carries the server's bare
        // missing-activity word. The table reads it as no phrase (the
        // cell marker, the foot detail line, never the word).
        let mut row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        row.doing = Some("/tmp/work/repo-a".to_string());
        row.activity = Some(crate::words::UNKNOWN_WORD.to_string());
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows[0].doing, "", "the missing word never reaches the row");
        assert_eq!(ColumnId::Doing.cell(&rows[0], false), "·");
        let detail = detail_line(Some(&rows[0]), Some(1000.0), false).expect("a live row details");
        assert!(
            detail.starts_with("doing · "),
            "the detail line dots the miss, got {detail:?}"
        );
        assert!(!detail.contains("unknown"), "no miss word, got {detail:?}");
    }

    #[test]
    fn the_reverse_sort_flips_every_key_and_keeps_ties_stable() {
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
        let (rows, _) = visible_lines(&doc, SortKey::Running, true, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        // Shortest first now, the tied pair still in snapshot order.
        assert_eq!(ids, vec!["agent-a", "agent-b", "agent-c"]);
        let (rows, _) = visible_lines(&doc, SortKey::Ticket, true, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-c", "agent-b", "agent-a"]);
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
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        // agent-c ran longest (950 s), then the tied pair in snapshot order.
        assert_eq!(ids, vec!["agent-c", "agent-a", "agent-b"]);
    }

    #[test]
    fn rows_without_a_reading_pin_last_in_both_directions() {
        let mut unknown = full_row(
            "agent-?", "proj-a", "repo-a", 9, "worker", "running", 100.0, "No stamp",
        );
        unknown.started_at = None;
        let doc = doc_with(
            vec![
                unknown,
                full_row(
                    "agent-a", "proj-a", "repo-a", 1, "worker", "running", 100.0, "Short",
                ),
                full_row(
                    "agent-c", "proj-a", "repo-a", 3, "worker", "running", 50.0, "Long",
                ),
            ],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-c", "agent-a", "agent-?"]);
        assert_eq!(rows[2].running, "?");
        let (rows, _) = visible_lines(&doc, SortKey::Running, true, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        // Reversed still pins the unread row last: the screen invents
        // no run time to head the table with.
        assert_eq!(ids, vec!["agent-a", "agent-c", "agent-?"]);
    }

    #[test]
    fn the_long_mark_mirrors_the_warning_glyph_pair() {
        assert_eq!(
            crate::glyphs::glyph("warning").map(|g| (g.unicode, g.ascii)),
            Some(('▲', '^')),
            "the long mark never drifts from the table"
        );
        let mut long = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        long.long = Some(true);
        let doc = doc_with(vec![long], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(ColumnId::Running.cell(&rows[0], false), "▲ 15m");
        assert_eq!(ColumnId::Running.cell(&rows[0], true), "^ 15m");
        let plain = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        let (rows, _) = visible_lines(&plain, SortKey::Running, false, true);
        assert_eq!(ColumnId::Running.cell(&rows[0], false), "15m");
        assert_eq!(ColumnId::Running.cell(&rows[0], true), "15m");
    }

    #[test]
    fn narrow_rows_keep_the_long_mark_on_the_first_line() {
        let mut long = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        long.long = Some(true);
        let doc = doc_with(vec![long], 1000.0);
        for (ascii, mark) in [(false, "▲ 15m"), (true, "^ 15m")] {
            let frame = agents_frame(
                SortKey::Running,
                false,
                true,
                Some(&doc),
                Some("agent-1"),
                0,
                crate::render::Outage::Live { read_s: None },
                50,
                24,
                1,
                ascii,
                false,
                "hint".to_string(),
                "",
                &crate::peek::PeekState::default(),
                false,
            );
            let first = frame
                .lines
                .iter()
                .find(|line| line.contains("repo-a#1"))
                .unwrap_or_else(|| panic!("the narrow row draws, got {:?}", frame.lines));
            assert!(
                first.contains(mark),
                "the narrow first line keeps the long mark {mark:?}, got {first:?}"
            );
        }
    }

    #[test]
    fn agents_peek_windows_the_tail_at_120x40() {
        // The Agents peek reads the newest entries: with sixty
        // entries and room for a fraction, the newest entry draws
        // under its follow title while the oldest never does, never
        // the head of the document.
        let row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        let doc = doc_with(vec![row], 1000.0);
        let lines: Vec<crate::model::PeekLine> = (0..60)
            .map(|n| crate::model::PeekLine {
                at: format!("19:40:{n:02}"),
                kind: String::new(),
                text: format!("entry {n}"),
                head: true,
            })
            .collect();
        let peek_state = crate::peek::PeekState {
            open: true,
            following: true,
            scroll: crate::popup::TAIL_SCROLL,
            shown: Some(crate::peek::PeekTarget {
                id: "agent-1".to_string(),
                repo: "repo-a".to_string(),
                number: 1,
                role: Some("worker".to_string()),
            }),
            doc: Some(crate::model::PeekDoc {
                state: "ready".to_string(),
                lines,
                truncated: true,
            }),
            ..crate::peek::PeekState::default()
        };
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            Some("agent-1"),
            0,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &peek_state,
            false,
        );
        assert!(
            frame.lines.iter().any(|line| line.contains("(following)")),
            "the tail window keeps the follow title, got {:?}",
            frame.lines
        );
        assert!(
            frame.lines.iter().any(|line| line.contains("entry 59")),
            "the newest entry draws, got {:?}",
            frame.lines
        );
        assert!(
            !frame.lines.iter().any(|line| line.contains("entry 0")),
            "the oldest entry never draws, got {:?}",
            frame.lines
        );
    }

    /// The display-column start of a needle in a frame line: the
    /// width of everything before its first appearance, so span
    /// offsets assert against the drawn text, never the cell math.
    fn needle_start(line: &str, needle: &str) -> usize {
        let byte = line
            .find(needle)
            .unwrap_or_else(|| panic!("the {needle:?} needle draws, got {line:?}"));
        crate::table::display_width(&line[..byte])
    }

    #[test]
    fn row_cells_tone_only_the_long_mark_and_the_dead_prefix() {
        // Only the glyph-bearing runs keep a status tone: the
        // running-long mark reads warn, the dead-row prefix reads
        // the row's status tone (dim for ended rows); every other
        // cell reads the text tier, so a plain running row is all
        // text.
        let mut long = full_row(
            "agent-long",
            "proj-a",
            "repo-a",
            1,
            "worker",
            "running",
            100.0,
            "A",
        );
        long.long = Some(true);
        let doc = doc_with(
            vec![
                long,
                full_row(
                    "agent-dead",
                    "proj-a",
                    "repo-a",
                    2,
                    "worker",
                    "failed",
                    10.0,
                    "Old",
                ),
                full_row(
                    "agent-gone",
                    "proj-a",
                    "repo-a",
                    3,
                    "worker",
                    "ended",
                    10.0,
                    "Gone",
                ),
                full_row(
                    "agent-ok", "proj-a", "repo-a", 4, "worker", "running", 200.0, "New",
                ),
            ],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, false);
        let by_id = |id: &str| {
            rows.iter()
                .find(|line| line.id == id)
                .unwrap_or_else(|| panic!("the {id} row builds, got {rows:?}"))
                .clone()
        };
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
        let running = ColumnId::Running;
        let title = ColumnId::Title;
        assert_eq!(
            running.segments(&by_id("agent-long"), false),
            vec![
                CellSeg::plain("▲".to_string(), Tone::Warn),
                CellSeg::plain(" 15m".to_string(), Tone::Text),
            ],
            "the long mark reads warn beside a neutral run time"
        );
        assert_eq!(
            running.segments(&by_id("agent-long"), true),
            vec![
                CellSeg::plain("^".to_string(), Tone::Warn),
                CellSeg::plain(" 15m".to_string(), Tone::Text),
            ],
            "the ascii long mark reads warn too"
        );
        assert_eq!(
            title.segments(&by_id("agent-dead"), false),
            vec![
                CellSeg::plain("✕ failed".to_string(), Tone::Err),
                CellSeg::plain(" Old".to_string(), Tone::Text),
            ],
            "the failed prefix reads err beside a neutral title"
        );
        assert_eq!(
            title.segments(&by_id("agent-gone"), false),
            vec![
                CellSeg::plain("○ ended".to_string(), Tone::Idle),
                CellSeg::plain(" Gone".to_string(), Tone::Text),
            ],
            "the ended prefix reads idle beside a neutral title"
        );
        for col in cols {
            if col == running || col == title {
                continue;
            }
            for id in ["agent-long", "agent-dead", "agent-gone", "agent-ok"] {
                let runs = col.segments(&by_id(id), false);
                assert!(
                    runs.iter().all(|run| run.tone == Tone::Text),
                    "the {id} {col:?} cell stays neutral, got {runs:?}"
                );
            }
        }
        for col in cols {
            for run in col.segments(&by_id("agent-ok"), false) {
                assert_eq!(
                    run.tone,
                    Tone::Text,
                    "a plain running row carries no status tone, got {run:?}"
                );
            }
        }
    }

    #[test]
    fn frames_span_only_the_glyph_and_the_long_mark() {
        // The wide table and the two-line rows agree: the divider
        // glyph keeps the group tone (ok for a running group), the
        // long mark reads warn, the dead prefix reads err, and a
        // word with no glyph carries no span.
        let mut long = full_row(
            "agent-long",
            "proj-a",
            "repo-a",
            1,
            "worker",
            "running",
            100.0,
            "A",
        );
        long.long = Some(true);
        let doc = doc_with(
            vec![
                long,
                full_row(
                    "agent-dead",
                    "proj-a",
                    "repo-a",
                    2,
                    "worker",
                    "failed",
                    10.0,
                    "Old",
                ),
                full_row(
                    "agent-new",
                    "proj-a",
                    "repo-a",
                    3,
                    "worker",
                    "mystery",
                    100.0,
                    "New",
                ),
            ],
            1000.0,
        );
        let frame_at = |width: u16| {
            agents_frame(
                SortKey::Running,
                false,
                true,
                Some(&doc),
                Some("agent-long"),
                3,
                crate::render::Outage::Live { read_s: None },
                width,
                40,
                1,
                false,
                false,
                "hint".to_string(),
                "",
                &crate::peek::PeekState::default(),
                false,
            )
        };
        for width in [50u16, 140u16] {
            let frame = frame_at(width);
            assert_eq!(frame.lines.len(), frame.spans.len());
            let tag = format!("{width}");
            // The running divider glyph keeps ok; the unknown word
            // groups bare with no span.
            let at = frame
                .lines
                .iter()
                .position(|line| line.contains("running (1)"))
                .unwrap_or_else(|| panic!("{tag}: the running divider draws"));
            assert_eq!(
                frame.tones[at],
                Tone::Text,
                "{tag}: the divider reads neutral"
            );
            let start = needle_start(&frame.lines[at], "●");
            assert_eq!(
                frame.spans[at],
                vec![ToneSpan {
                    start,
                    end: start + crate::table::display_width("●"),
                    tone: Tone::Ok,
                    bold: false,
                }],
                "{tag}: only the running glyph keeps ok"
            );
            let at = frame
                .lines
                .iter()
                .position(|line| line.contains("mystery (1)"))
                .unwrap_or_else(|| panic!("{tag}: the unknown divider draws"));
            assert!(
                frame.spans[at].is_empty(),
                "{tag}: the glyphless divider carries no span"
            );
            // The long mark reads warn on the row's first line
            // (the counts line carries its own `▲` clause, so the
            // ticket pins the row). The fitted table row also spans
            // its neutral runs; only the toned run asserts.
            let at = frame
                .lines
                .iter()
                .position(|line| line.contains("repo-a#1") && line.contains("▲"))
                .unwrap_or_else(|| panic!("{tag}: the long mark draws"));
            let start = needle_start(&frame.lines[at], "▲");
            let toned: Vec<&ToneSpan> = frame.spans[at]
                .iter()
                .filter(|span| span.tone != Tone::Text)
                .collect();
            assert_eq!(
                toned,
                vec![&ToneSpan {
                    start,
                    end: start + crate::table::display_width("▲"),
                    tone: Tone::Warn,
                    bold: false,
                }],
                "{tag}: only the long mark reads warn"
            );
            // The dead prefix reads err on the title line (the
            // divider names the group without the row's title, so
            // the title pins the row).
            let at = frame
                .lines
                .iter()
                .position(|line| line.contains("✕ failed") && line.contains("Old"))
                .unwrap_or_else(|| panic!("{tag}: the failed row draws"));
            let start = needle_start(&frame.lines[at], "✕");
            let toned: Vec<&ToneSpan> = frame.spans[at]
                .iter()
                .filter(|span| span.tone != Tone::Text)
                .collect();
            assert_eq!(
                toned,
                vec![&ToneSpan {
                    start,
                    end: start + crate::table::display_width("✕ failed"),
                    tone: Tone::Err,
                    bold: false,
                }],
                "{tag}: only the dead prefix reads err"
            );
        }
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
        let (rows, _) = visible_lines(&doc, SortKey::Ticket, false, true);
        let ids: Vec<&str> = rows.iter().map(|line| line.id.as_str()).collect();
        assert_eq!(ids, vec!["agent-a", "agent-b"]);
        let (rows, _) = visible_lines(&doc, SortKey::Project, false, true);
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
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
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
        let (rows, hidden) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(hidden, 1);
        let (rows, hidden) = visible_lines(&doc, SortKey::Running, false, false);
        assert_eq!(rows.len(), 2);
        assert_eq!(hidden, 0);
        assert_eq!(rows[1].id, "agent-ended");
    }

    #[test]
    fn rows_without_an_id_never_reach_the_screen() {
        let doc = doc_with(vec![AgentRow::default(), row("agent-a")], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].id, "agent-a");
    }

    #[test]
    fn the_header_counts_roles_projects_and_the_host_cap() {
        // The role and project words come from the server, never
        // from the listed rows: one extra finished row on screen
        // moves no server tally.
        let mut doc = doc_with(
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
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 2, "reviewer": 1},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 3,
            "by_project": {"proj-a": 2, "proj-b": 1},
        })));
        assert_eq!(
            header_line(&doc, false),
            "3 of 10 slots | 2 workers, 1 reviewer | proj-a 2, proj-b 1"
        );
        assert_eq!(host_cap(&doc), Some(10));
    }

    #[test]
    fn the_header_shows_the_cap_when_the_snapshot_carries_it() {
        let mut doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 1,
        })));
        assert_eq!(header_line(&doc, false), "1 of 10 slots");
        assert_eq!(host_cap(&doc), Some(10));
    }

    #[test]
    fn the_header_counts_running_long_only_when_the_server_sends_it() {
        let mut long = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        long.long = Some(true);
        let mut doc = doc_with(
            vec![
                long,
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
                ),
            ],
            1000.0,
        );
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 2},
            "long": 1,
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 2,
            "by_project": {"proj-a": 2},
        })));
        assert_eq!(
            header_line(&doc, false),
            "2 of 10 slots | 2 workers | proj-a 2 | ▲ 1 running long"
        );
        assert_eq!(
            header_line(&doc, true),
            "2 of 10 slots | 2 workers | proj-a 2 | ^ 1 running long"
        );
        let plain = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        assert_eq!(header_line(&plain, false), "");
    }

    #[test]
    fn the_header_skips_ended_rows_for_the_running_long_count() {
        // An ended row the server still marks long never joins the
        // clause: only live rows read as running long. A stale
        // server verdict on a finished run stays out of the tally,
        // and an empty live set reads no clause at all.
        let mut ended = full_row(
            "agent-9", "proj-a", "repo-a", 9, "worker", "ended", 100.0, "Gone",
        );
        ended.long = Some(true);
        let mut doc = doc_with(vec![ended], 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 1},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 1,
            "by_project": {"proj-a": 1},
        })));
        assert_eq!(
            header_line(&doc, false),
            "1 of 10 slots | 1 worker | proj-a 1"
        );
        let mut live = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        live.long = Some(true);
        let mut gone = full_row(
            "agent-2", "proj-a", "repo-a", 2, "worker", "ended", 100.0, "B",
        );
        gone.long = Some(true);
        let mut failed = full_row(
            "agent-3", "proj-a", "repo-a", 3, "worker", "failed", 100.0, "C",
        );
        failed.long = Some(true);
        let mut lost = full_row(
            "agent-4", "proj-a", "repo-a", 4, "worker", "lost", 100.0, "D",
        );
        lost.long = Some(true);
        let mut mixed = doc_with(vec![live, gone, failed, lost], 1000.0);
        mixed.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 4},
        })));
        mixed.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 4,
            "by_project": {"proj-a": 4},
        })));
        assert_eq!(
            header_line(&mixed, false),
            "4 of 10 slots | 4 workers | proj-a 4 | ▲ 1 running long"
        );
        let (rows, _) = visible_lines(&mixed, SortKey::Running, false, false);
        for id in ["agent-2", "agent-3", "agent-4"] {
            let line = rows
                .iter()
                .find(|line| line.id == id)
                .unwrap_or_else(|| panic!("the {id} row builds"));
            assert!(
                !is_running_long(line),
                "{id} keeps a stale verdict out of the tally"
            );
            assert_eq!(
                ColumnId::Running.cell(line, false),
                line.running,
                "{id} carries no long mark on its run time"
            );
        }
    }

    #[test]
    fn the_header_reads_the_server_long_tally_not_the_rows() {
        // The clause reads `agents_summary.long` verbatim: the server
        // counts running and quiet rows only, so the header trusts its
        // tally even when the rows at hand disagree. Two with no long
        // row still reads two; zero with a live long row reads no
        // clause at all (the old-server backstop below counts rows
        // only when the snapshot carries no tally).
        let mut tallied = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 100.0, "B",
                ),
            ],
            1000.0,
        );
        tallied.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 2},
            "long": 2,
        })));
        tallied.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 2,
            "by_project": {"proj-a": 2},
        })));
        assert_eq!(
            header_line(&tallied, false),
            "2 of 10 slots | 2 workers | proj-a 2 | ▲ 2 running long"
        );
        let mut live_long = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        live_long.long = Some(true);
        let mut zeroed = doc_with(vec![live_long], 1000.0);
        zeroed.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 1},
            "long": 0,
        })));
        zeroed.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 1,
            "by_project": {"proj-a": 1},
        })));
        assert_eq!(
            header_line(&zeroed, false),
            "1 of 10 slots | 1 worker | proj-a 1"
        );
    }

    #[test]
    fn the_header_leaves_out_the_long_clause_with_no_running_agent() {
        // The ticket's shape: 213 ended agents, none running. Every
        // row keeps a stale long verdict, the way a snapshot from
        // before the server cleared them reads. With the tally the
        // header reads no clause; without it the live-row backstop
        // reads none either.
        let stale_verdicts = || {
            (0..213)
                .map(|n| {
                    let mut row = full_row(
                        &format!("agent-{n}"),
                        "proj-a",
                        "repo-a",
                        (n + 1) as u64,
                        "worker",
                        "ended",
                        100.0,
                        "Gone",
                    );
                    row.long = Some(true);
                    row
                })
                .collect::<Vec<AgentRow>>()
        };
        let mut doc = doc_with(stale_verdicts(), 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {},
            "long": 0,
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 0,
        })));
        assert_eq!(header_line(&doc, false), "0 of 10 slots");
        let mut old = doc_with(stale_verdicts(), 1000.0);
        old.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {},
        })));
        old.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 0,
        })));
        assert_eq!(header_line(&old, false), "0 of 10 slots");
    }

    #[test]
    fn the_header_reads_zero_and_two_hundred_agents() {
        let mut empty = doc_with(Vec::new(), 1000.0);
        empty.agents_summary = Some(Section::Data(serde_json::json!({"by_role": {}})));
        empty.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 0,
        })));
        assert_eq!(header_line(&empty, false), "0 of 10 slots");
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
        let mut big = doc_with(many, 1000.0);
        big.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 200},
        })));
        big.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 210,
            "live": 200,
            "by_project": {"proj-a": 200},
        })));
        assert_eq!(
            header_line(&big, false),
            "200 of 210 slots | 200 workers | proj-a 200"
        );
        let (rows, _) = visible_lines(&big, SortKey::Running, false, true);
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
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(rows[0].title, "Fix the board twice");
        assert!(!rows[0].title.chars().any(|c| c.is_control()));
        let frame = agents_frame(
            SortKey::Running,
            false,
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
            &crate::peek::PeekState::default(),
            false,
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
            false,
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
            &crate::peek::PeekState::default(),
            false,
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
                false,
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
                &crate::peek::PeekState::default(),
                false,
            );
            for line in &frame.lines {
                assert!(
                    crate::table::display_width(line) <= width as usize,
                    "no line overflows {width}, got {line:?}"
                );
            }
            assert_eq!(frame.lines.len(), frame.tones.len());
            assert_eq!(frame.lines.len(), frame.spans.len());
            let at = frame.selected.expect("the selection shows");
            assert!(
                frame.lines[at].contains("repo-a#1"),
                "the selected line is the agent-1 row, got {:?}",
                frame.lines[at]
            );
        }
    }

    #[test]
    fn the_saved_copy_marks_the_table_title() {
        // The saved copy marks the table title with the saved mark
        // like every Home pane title, in both glyph sets (the mark
        // is ASCII-clean, so one form serves both); a live frame
        // keeps the bare title, so the mark never leaks onto live
        // data. The mark rides the title into the border, so no line
        // overflows the width.
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        for ascii in [false, true] {
            let frame = agents_frame(
                SortKey::Running,
                false,
                true,
                Some(&doc),
                Some("agent-1"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                24,
                1,
                ascii,
                false,
                "hint".to_string(),
                "",
                &crate::peek::PeekState::default(),
                true,
            );
            let title = frame
                .lines
                .iter()
                .find(|line| line.contains("Agents (1)"))
                .unwrap_or_else(|| panic!("the marked title draws, got {:?}", frame.lines));
            assert!(
                title.contains("Agents (1) (saved)"),
                "the saved mark rides the table title, got {title:?}"
            );
            for line in &frame.lines {
                assert!(
                    crate::table::display_width(line) <= 80,
                    "no line overflows 80, got {line:?}"
                );
            }
            let live = agents_frame(
                SortKey::Running,
                false,
                true,
                Some(&doc),
                Some("agent-1"),
                3,
                crate::render::Outage::Live { read_s: None },
                80,
                24,
                1,
                ascii,
                false,
                "hint".to_string(),
                "",
                &crate::peek::PeekState::default(),
                false,
            );
            assert!(
                live.lines.iter().any(|line| line.contains("Agents (1)")),
                "the live title draws, got {:?}",
                live.lines
            );
            assert!(
                !live.lines.iter().any(|line| line.contains("(saved)")),
                "no saved mark reaches a live title, got {:?}",
                live.lines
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
            false,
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
            &crate::peek::PeekState::default(),
            false,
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
    fn narrow_overflow_counts_hidden_agents_not_dividers() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
                ),
                full_row(
                    "agent-2", "proj-a", "repo-a", 2, "worker", "running", 200.0, "B",
                ),
                full_row(
                    "agent-3", "proj-a", "repo-a", 3, "worker", "failed", 300.0, "C",
                ),
                full_row(
                    "agent-4", "proj-a", "repo-a", 4, "worker", "failed", 400.0, "D",
                ),
            ],
            1000.0,
        );
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            Some("agent-1"),
            0,
            crate::render::Outage::Live { read_s: None },
            40,
            12,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &crate::peek::PeekState::default(),
            false,
        );
        assert!(
            frame.lines.iter().any(|line| line == "2 more"),
            "two hidden agents read as 2 more, got {:?}",
            frame.lines
        );
    }

    #[test]
    fn a_row_with_no_activity_reads_the_empty_marker() {
        let mut row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A title",
        );
        row.doing = Some("/tmp/work/repo-a".to_string());
        row.activity = None;
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(ColumnId::Doing.cell(&rows[0], false), "·");
        assert_eq!(ColumnId::Doing.cell(&rows[0], true), "-");
    }

    #[test]
    fn plain_prints_lowercase_heads_and_uncut_rows() {
        let long = "a very long title that no ruled table would ever fit whole ".repeat(4);
        let mut doc = doc_with(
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
        doc.agents_summary = Some(Section::Data(serde_json::json!({
            "by_role": {"worker": 2, "reviewer": 1},
        })));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 6,
            "live": 3,
            "by_project": {"proj-a": 2, "proj-b": 1},
        })));
        let lines = agents_plain_lines(
            SortKey::Running,
            false,
            Some(&doc),
            3,
            crate::render::Outage::Live { read_s: None },
            false,
        );
        assert_eq!(
            lines[1], "3 of 6 slots | 2 workers, 1 reviewer | proj-a 2, proj-b 1",
            "the same server-counts header, got {:?}",
            lines[1]
        );
        assert_eq!(
            lines[2], "ticket    project role     started by  running model doing   title",
            "heads pad to the widest cell like every row, got {:?}",
            lines[2]
        );
        for column in [
            ColumnId::Ticket,
            ColumnId::Project,
            ColumnId::Role,
            ColumnId::StartedBy,
            ColumnId::Running,
            ColumnId::Model,
            ColumnId::Doing,
            ColumnId::Title,
        ] {
            assert_eq!(
                column.plain_head(),
                column.header().to_lowercase(),
                "the plain head mirrors the column header"
            );
        }
        // Title, counts, heads, then one divider plus one row per
        // group: running, failed, ended.
        assert_eq!(lines.len(), 9, "groups divide the rows, got {lines:?}");
        assert_eq!(lines[3], "● running (1)");
        assert!(
            lines[4].contains(&long),
            "titles never cut, got {:?}",
            lines[4]
        );
        assert!(
            lines[4].starts_with("repo-a#41 proj-a  worker   hand        2h45    m1    working "),
            "every column pads to the widest cell, got {:?}",
            lines[4]
        );
        assert_eq!(lines[5], "✕ failed (1)");
        assert!(
            lines[6].contains("✕ failed Short"),
            "the dead row keeps the Home mark, got {:?}",
            lines[6]
        );
        assert_eq!(lines[7], "○ ended (1)");
        assert!(
            lines[8].contains("ended Old"),
            "ended rows print (no `za` in a one-shot print), got {:?}",
            lines[8]
        );
        for line in &lines {
            assert!(
                !line.chars().any(|c| c.is_control()),
                "no control byte reaches the print, got {line:?}"
            );
        }
    }

    #[test]
    fn plain_columns_start_at_the_same_display_column() {
        // A long title and a CJK title share the table with a short
        // one: every column but the last pads by display width, so
        // the title column starts at the same display column on
        // every row and no line trails blanks.
        let long = "a very long title that must survive whole "
            .repeat(3)
            .trim_end()
            .to_string();
        let cjk = "日本語のタイトル直し";
        let doc = doc_with(
            vec![
                full_row(
                    "hand-1", "proj-a", "repo-a", 41, "worker", "running", 100.0, &long,
                ),
                full_row(
                    "coord-2", "proj-b", "repo-b", 7, "reviewer", "running", 200.0, &cjk,
                ),
                full_row(
                    "agent-3", "proj-a", "repo-a", 40, "worker", "running", 300.0, "Old",
                ),
            ],
            10_000.0,
        );
        let lines = agents_plain_lines(
            SortKey::Running,
            false,
            Some(&doc),
            3,
            crate::render::Outage::Live { read_s: None },
            false,
        );
        assert!(
            lines.iter().any(|line| line.contains(&long)),
            "the long title survives whole, got {lines:?}"
        );
        assert!(
            lines.iter().any(|line| line.contains(&cjk)),
            "the CJK title survives whole, got {lines:?}"
        );
        let rows: Vec<&String> = lines
            .iter()
            .filter(|line| line.starts_with("repo-"))
            .collect();
        assert_eq!(rows.len(), 3, "three agent rows print, got {lines:?}");
        for line in &rows {
            assert_eq!(
                line.trim_end(),
                line.as_str(),
                "no row trails blanks, got {line:?}"
            );
        }
        // Strip each row's own title: what stays behind (every
        // column but the last plus the separators) must measure the
        // same in display columns on every row, whatever the title
        // holds. `strip_suffix` needs the exact title text, so a
        // cut title fails the strip before it can pass the width.
        let titles = [&long as &str, &cjk as &str, "Old"];
        let mut stems = Vec::new();
        for (line, title) in rows.iter().zip(titles.iter()) {
            let stem = line
                .strip_suffix(*title)
                .unwrap_or_else(|| panic!("the row keeps its title whole, got {line:?}"));
            assert!(
                stem.ends_with(' '),
                "the separator stands between doing and title, got {line:?}"
            );
            stems.push(crate::table::display_width(stem));
        }
        assert_eq!(
            stems[0], stems[1],
            "the long and CJK titles start at the same column"
        );
        assert_eq!(
            stems[1], stems[2],
            "the CJK and short titles start at the same column"
        );
    }

    #[test]
    fn plain_with_no_agents_names_that_and_the_next_starts() {
        // A one-shot print names no keys, so with no rows it prints
        // the empty sentence plus the `Next starts` lines, like the
        // screen does, instead of bare heads.
        let mut doc = doc_with(Vec::new(), 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({"by_role": {}})));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 0,
        })));
        doc.plan = Some(crate::model::Plan {
            next: Some(crate::model::ListOrUnknown::Items(vec![
                crate::model::PlanNext {
                    what: Some("start workers".to_string()),
                    ticket: Some("repo-a#41".to_string()),
                    waits: Some("quota".to_string()),
                    ..Default::default()
                },
            ])),
            ..Default::default()
        });
        let lines = agents_plain_lines(
            SortKey::Running,
            false,
            Some(&doc),
            3,
            crate::render::Outage::Live { read_s: None },
            false,
        );
        assert!(
            lines.iter().any(|line| line == words::NO_AGENTS_RUNNING),
            "the empty sentence prints, got {lines:?}"
        );
        assert!(
            lines
                .iter()
                .any(|line| line.contains("start workers repo-a#41 (quota)")),
            "the next starts print with it, got {lines:?}"
        );
        assert!(
            !lines.iter().any(|line| line.contains("ticket")),
            "bare heads never print for no rows, got {lines:?}"
        );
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
            false,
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
            false,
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

    #[test]
    fn the_frame_groups_rows_behind_dividers_with_counts() {
        let doc = doc_with(
            vec![
                full_row(
                    "agent-live",
                    "proj-a",
                    "repo-a",
                    1,
                    "worker",
                    "running",
                    900.0,
                    "New",
                ),
                full_row(
                    "agent-quiet",
                    "proj-a",
                    "repo-a",
                    2,
                    "worker",
                    "quiet",
                    800.0,
                    "Hush",
                ),
                full_row(
                    "agent-lost",
                    "proj-a",
                    "repo-a",
                    3,
                    "worker",
                    "lost",
                    100.0,
                    "Gone",
                ),
                full_row(
                    "agent-dead",
                    "proj-a",
                    "repo-a",
                    4,
                    "worker",
                    "failed",
                    10.0,
                    "Old",
                ),
            ],
            1000.0,
        );
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            Some("agent-live"),
            0,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &crate::peek::PeekState::default(),
            false,
        );
        let text = frame.lines.join("\n");
        for divider in ["● running (1)", "◐ quiet (1)", "✕ lost (1)", "✕ failed (1)"] {
            assert!(
                text.contains(divider),
                "the frame divides {divider:?}, got {text:?}"
            );
        }
        let running = text.find("● running (1)").unwrap();
        let quiet = text.find("◐ quiet (1)").unwrap();
        let lost = text.find("✕ lost (1)").unwrap();
        let failed = text.find("✕ failed (1)").unwrap();
        assert!(
            running < quiet && quiet < lost && lost < failed,
            "groups read running, quiet, lost, failed, got {text:?}"
        );
        assert!(
            text.find("repo-a#1").unwrap() < text.find("repo-a#3").unwrap(),
            "live rows list before the lost ones, got {text:?}"
        );
    }

    #[test]
    fn a_novel_status_word_groups_under_its_own_bare_divider() {
        // A word the table never saw groups under itself, borrowing
        // no glyph: the divider renders the bare word and count.
        assert_eq!(divider_text("migrating", 1, false), "migrating (1)");
        assert_eq!(divider_text("migrating", 2, true), "migrating (2)");
        let doc = doc_with(
            vec![
                full_row(
                    "agent-live",
                    "proj-a",
                    "repo-a",
                    1,
                    "worker",
                    "running",
                    900.0,
                    "New",
                ),
                full_row(
                    "agent-new",
                    "proj-a",
                    "repo-a",
                    2,
                    "worker",
                    "migrating",
                    800.0,
                    "Moved",
                ),
            ],
            1000.0,
        );
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            Some("agent-live"),
            0,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &crate::peek::PeekState::default(),
            false,
        );
        let text = frame.lines.join("\n");
        assert!(
            text.contains("● running (1)"),
            "the known group keeps its divider, got {text:?}"
        );
        assert!(
            text.contains("migrating (1)"),
            "the novel word divides under itself, got {text:?}"
        );
        assert!(
            !text.contains("● migrating") && !text.contains("✕ migrating"),
            "the novel divider borrows no glyph, got {text:?}"
        );
        let running = text.find("● running (1)").unwrap();
        let novel = text.find("migrating (1)").unwrap();
        assert!(
            running < novel,
            "the novel group lists after the known live one, got {text:?}"
        );
        assert!(
            text.find("repo-a#2").unwrap() > novel,
            "the novel row lists under its divider, got {text:?}"
        );
    }

    #[test]
    fn the_detail_line_names_doing_model_and_id_for_a_live_row() {
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(
            detail_line(Some(&rows[0]), Some(1000.0), false),
            Some("doing working   model m1   id agent-1".to_string())
        );
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            Some("agent-1"),
            0,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &crate::peek::PeekState::default(),
            false,
        );
        assert!(
            frame
                .lines
                .iter()
                .any(|line| line.contains("doing working   model m1   id agent-1")),
            "the foot of the table details the selection, got {:?}",
            frame.lines
        );
    }

    #[test]
    fn the_detail_line_masks_a_token_in_the_activity_phrase() {
        // Ticket 1790: the detail line reads the activity phrase
        // through the shared scrub, so a pasted credential masks to
        // the marker instead of reaching the screen. The token stays
        // built, never literal.
        let prefix = ["gh", "p_"].join("");
        let mut row = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        row.activity = Some(format!("running tests {prefix}abcDEF123"));
        let doc = doc_with(vec![row], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        let detail = detail_line(Some(&rows[0]), Some(1000.0), false).expect("a live row details");
        assert!(
            !detail.contains("abcDEF123"),
            "no token body survives, got {detail:?}"
        );
        assert!(
            detail.contains("[redacted]"),
            "the mask names the redaction, got {detail:?}"
        );
        assert!(
            detail.starts_with("doing running tests "),
            "the phrase still reads, got {detail:?}"
        );
    }

    #[test]
    fn the_detail_line_names_status_and_last_seen_for_a_dead_row() {
        let mut dead = full_row(
            "agent-dead",
            "proj-a",
            "repo-a",
            40,
            "worker",
            "failed",
            10.0,
            "Old",
        );
        dead.last_seen = Some(900.0);
        let doc = doc_with(vec![dead], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(
            detail_line(Some(&rows[0]), Some(1000.0), false),
            Some("✕ failed, last seen 1m".to_string())
        );
        assert_eq!(
            detail_line(Some(&rows[0]), None, false),
            Some("✕ failed, last seen ?".to_string())
        );
        assert_eq!(detail_line(None, Some(1000.0), false), None);
    }

    #[test]
    fn the_detail_line_leads_long_rows_with_why() {
        let mut long = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        long.long = Some(true);
        long.typical_s = Some(34.0 * 60.0);
        let doc = doc_with(vec![long], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(
            detail_line(Some(&rows[0]), Some(1000.0), false),
            Some(
                "why running long: proj-a workers typically take 34m   doing working   model m1   id agent-1"
                    .to_string()
            )
        );
        let mut bare = full_row(
            "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
        );
        bare.long = Some(true);
        let doc = doc_with(vec![bare], 1000.0);
        let (rows, _) = visible_lines(&doc, SortKey::Running, false, true);
        assert_eq!(
            detail_line(Some(&rows[0]), Some(1000.0), false),
            Some("why running long   doing working   model m1   id agent-1".to_string())
        );
        let plain = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        let (rows, _) = visible_lines(&plain, SortKey::Running, false, true);
        assert_eq!(
            detail_line(Some(&rows[0]), Some(1000.0), false),
            Some("doing working   model m1   id agent-1".to_string())
        );
    }

    #[test]
    fn an_empty_agent_list_names_no_agents_and_the_next_starts() {
        let mut doc = doc_with(Vec::new(), 1000.0);
        doc.agents_summary = Some(Section::Data(serde_json::json!({"by_role": {}})));
        doc.capacity = Some(Section::Data(serde_json::json!({
            "total_cap": 10,
            "live": 0,
        })));
        doc.plan = Some(crate::model::Plan {
            next: Some(crate::model::ListOrUnknown::Items(vec![
                crate::model::PlanNext {
                    what: Some("start workers".to_string()),
                    ticket: Some("repo-a#41".to_string()),
                    waits: Some("quota".to_string()),
                    ..Default::default()
                },
            ])),
            ..Default::default()
        });
        let frame = agents_frame(
            SortKey::Running,
            false,
            true,
            Some(&doc),
            None,
            0,
            crate::render::Outage::Live { read_s: None },
            80,
            24,
            1,
            false,
            false,
            "hint".to_string(),
            "",
            &crate::peek::PeekState::default(),
            false,
        );
        assert_eq!(frame.lines[1], "0 of 10 slots");
        assert_eq!(frame.lines[2], words::NO_AGENTS_RUNNING);
        assert_eq!(frame.lines[3], "start workers repo-a#41 (quota)");
        assert_eq!(frame.lines.last().unwrap(), "hint");
    }

    #[test]
    fn the_bottom_border_names_the_sort_and_its_direction() {
        let doc = doc_with(
            vec![full_row(
                "agent-1", "proj-a", "repo-a", 1, "worker", "running", 100.0, "A",
            )],
            1000.0,
        );
        for (reverse, word) in [(false, "sort: RUNNING"), (true, "sort: RUNNING (reversed)")] {
            let frame = agents_frame(
                SortKey::Running,
                reverse,
                true,
                Some(&doc),
                Some("agent-1"),
                0,
                crate::render::Outage::Live { read_s: None },
                120,
                40,
                1,
                false,
                false,
                "hint".to_string(),
                "",
                &crate::peek::PeekState::default(),
                false,
            );
            assert!(
                frame.lines.iter().any(|line| line.contains(word)),
                "the bottom border names {word:?}, got {:?}",
                frame.lines
            );
        }
    }
}
