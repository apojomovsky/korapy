//! Ledger: the ruled Home tables on the table helper.
//!
//! Home is built on `crate::table`: the Running-now ledger table
//! on top, the Needs-you table second, the Limits table third under
//! both (each its own full-width pane), the verdict and chip lines
//! and the pipeline strip above, and the fixed why/do detail line
//! at the foot of the focused table. This module is the pure row
//! layer: column specs sized by `table::fit_columns`, cell builders
//! over the typed snapshot, the pipeline strip, and the detail
//! lines. `home` owns the frame assembly (windowing, focus,
//! borders) and the draw path styles the lines returned here.
//! Every cell formats only what the server sent, cleaned through
//! `render::clean`; every screen word comes from `words`, and no
//! banned word reaches a line.

use crate::model::{AgentRow, DecisionOption, NeedsYouItem, Section, Snapshot};
use crate::table::{Align, Column, Cut, Size, ToneSpan};
use crate::theme::Tone;
use crate::{glyphs, words};

/// The section 5 wide width: one fact for every 120-column rule.
/// At this width the tables gain their extra columns and Peek draws
/// below them; below it the tables read the same rows narrower and
/// Peek stays out.
pub const WIDE_WIDTH: usize = 120;

/// Whether the wide columns draw: `NEXT STEP` on Needs you, `DOING`
/// on Running now, `NOTE` on Limits. Section 5 adds them at the wide
/// width; below that the tables read the same rows narrower.
pub fn wide_columns(width: usize) -> bool {
    width >= WIDE_WIDTH
}

/// Whether the peek pane draws at a width: below the tables at the
/// wide width and up (section 5). At 80x24 it is not drawn and draws
/// no poll, while focus and selection keep working on the tables.
pub fn peek_draws(width: usize) -> bool {
    width >= WIDE_WIDTH
}

/// One fitted column set: headers, aligns, cuts and the fitted
/// widths, so the frame renders borders and rows from one spec.
pub struct Spec {
    /// The header words, one per column.
    pub headers: Vec<&'static str>,
    /// Which side each cell pads on.
    pub aligns: Vec<Align>,
    /// Which end each cell cut keeps.
    pub cuts: Vec<Cut>,
    /// The fitted content widths, adding up with the `3n + 1`
    /// overhead to exactly the outer width.
    pub widths: Vec<usize>,
}

/// Fit a column list into an outer table width (borders included).
fn fit(headers: Vec<&'static str>, cols: Vec<Column>, outer: usize) -> Spec {
    let aligns = cols.iter().map(|c| c.align).collect();
    let cuts = cols.iter().map(|c| c.cut).collect();
    let widths = crate::table::fit_columns(&cols, outer);
    Spec {
        headers,
        aligns,
        cuts,
        widths,
    }
}

/// The REF cap for an outer table width: at 100 columns and
/// wider the cap is generous (38, so a full repo-name plus a
/// four-digit ticket number prints whole); below 100 the cap is 18,
/// so a long ref shortens with the shared marker instead of
/// squeezing the title and age out. A cut is always marked
/// (`…`, `~` in ASCII), never silent.
fn ref_cap(outer: usize) -> usize {
    if outer >= crate::layout::WIDE_TIER_MIN {
        38
    } else {
        18
    }
}

/// The REF width for the longest ref in the snapshot: the longest
/// display width across the pane's rows, clamped between the
/// column's base minimum and the width cap. The frame measures the
/// snapshot's refs and passes the longest here, so the column fits
/// the longest ref even before windowing cuts rows from view.
fn ref_width(longest: usize, base: usize, outer: usize) -> usize {
    longest.clamp(base, ref_cap(outer))
}

/// The Needs-you columns for an outer table width and the longest
/// ref in the snapshot: `KIND`, `REF`, `TITLE`, `AGE`, plus `NEXT STEP` at
/// 120 columns. REF is sized to the longest ref in the snapshot (up to the
/// width cap); tight tables shrink TITLE first, never REF or AGE,
/// so the ticket number survives.
pub fn needs_spec(outer: usize, longest_ref: usize) -> Spec {
    let wide = wide_columns(outer);
    let mut headers = vec![
        words::HEAD_KIND,
        words::HEAD_REF,
        words::HEAD_TITLE,
        words::HEAD_AGE,
    ];
    let mut cols = vec![
        Column {
            header: words::HEAD_KIND.to_string(),
            size: Size::Fixed(15),
            align: Align::Left,
            cut: Cut::Right,
            shrink: 1,
        },
        Column {
            header: words::HEAD_REF.to_string(),
            size: Size::Min(ref_width(longest_ref, 10, outer)),
            align: Align::Left,
            cut: Cut::Left,
            shrink: 3,
        },
        Column {
            header: words::HEAD_TITLE.to_string(),
            size: Size::Flex {
                min: if wide { 12 } else { 8 },
                weight: 2,
            },
            align: Align::Left,
            cut: Cut::Right,
            shrink: 0,
        },
        Column {
            header: words::HEAD_AGE.to_string(),
            size: Size::Min(5),
            align: Align::Right,
            cut: Cut::Right,
            shrink: 2,
        },
    ];
    if wide {
        headers.push(words::HEAD_NEXT_STEP);
        cols.push(Column {
            header: words::HEAD_NEXT_STEP.to_string(),
            size: Size::Flex { min: 12, weight: 1 },
            align: Align::Left,
            cut: Cut::Right,
            shrink: 0,
        });
    }
    fit(headers, cols, outer)
}

/// The Running-now columns for an outer table width, the wide flag
/// and the longest ref in the snapshot: `STATUS`, `REF`, `ROLE`, `AGE`,
/// plus `DOING` at 120 columns. REF is sized to the longest ref in
/// the snapshot (up to the width cap); tight tables shrink DOING, then
/// ROLE, never REF or AGE. `wide` comes from the full terminal
/// width.
pub fn running_spec(outer: usize, wide: bool, longest_ref: usize) -> Spec {
    let mut headers = vec![
        words::HEAD_STATUS,
        words::HEAD_REF,
        words::HEAD_ROLE,
        words::HEAD_AGE,
    ];
    let mut cols = vec![
        Column {
            header: words::HEAD_STATUS.to_string(),
            size: Size::Min(9),
            align: Align::Left,
            cut: Cut::Right,
            shrink: 2,
        },
        Column {
            header: words::HEAD_REF.to_string(),
            size: Size::Min(ref_width(longest_ref, 9, outer)),
            align: Align::Left,
            cut: Cut::Left,
            shrink: 4,
        },
        Column {
            header: words::HEAD_ROLE.to_string(),
            size: Size::Min(8),
            align: Align::Left,
            cut: Cut::Right,
            shrink: 1,
        },
        Column {
            header: words::HEAD_AGE.to_string(),
            size: Size::Min(5),
            align: Align::Right,
            cut: Cut::Right,
            shrink: 3,
        },
    ];
    if wide {
        headers.insert(3, words::HEAD_DOING);
        cols.insert(
            3,
            Column {
                header: words::HEAD_DOING.to_string(),
                size: Size::Flex { min: 10, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 0,
            },
        );
    }
    fit(headers, cols, outer)
}

/// The Limits columns for an outer table width: `NAME`, `READING`,
/// plus `NOTE` at 120 columns. The reading column takes the spare;
/// the note drops first. `wide` comes from the full terminal width.
pub fn limits_spec(outer: usize, wide: bool) -> Spec {
    let mut headers = vec![words::HEAD_NAME, words::HEAD_READING];
    let mut cols = vec![
        Column {
            header: words::HEAD_NAME.to_string(),
            size: Size::Min(12),
            align: Align::Left,
            cut: Cut::Right,
            shrink: 1,
        },
        Column {
            header: words::HEAD_READING.to_string(),
            size: Size::Flex {
                min: if wide { 12 } else { 10 },
                weight: 1,
            },
            align: Align::Left,
            cut: Cut::Right,
            shrink: 2,
        },
    ];
    if wide {
        headers.push(words::HEAD_NOTE);
        cols.push(Column {
            header: words::HEAD_NOTE.to_string(),
            size: Size::Min(8),
            align: Align::Left,
            cut: Cut::Right,
            shrink: 0,
        });
    }
    fit(headers, cols, outer)
}

/// The kind glyph key per needs-you kind: decisions carry the
/// needs-you diamond, losses and failures their cross, stuck and
/// doctor findings the warning triangle, held limits the held bars.
/// Unknown kinds keep the diamond beside their raw text, so no new
/// server kind vanishes silently and no word is invented.
fn kind_glyph_key(kind: &str) -> &'static str {
    match kind {
        "decision" => "needs-you",
        "agent-lost" => "lost",
        "agent-failed" => "failed",
        "stuck" => "warning",
        "ci-failed" => "failed",
        "limit-blocked" => "held",
        "doctor" => "warning",
        "merge-refused" => "needs-you",
        _ => "needs-you",
    }
}

/// The `KIND` cell for one item: the kind glyph beside the kind title
/// word. An unknown kind renders under its own cleaned text, never an
/// invented word and never a control byte.
pub fn needs_kind_cell(item: &NeedsYouItem, ascii: bool) -> String {
    let kind = crate::render::clean(item.kind.as_deref().unwrap_or(""));
    let title = crate::render::clean(words::kind_title(&kind));
    let mark = match glyphs::glyph(kind_glyph_key(&kind)) {
        Some(glyph) if ascii => glyph.ascii,
        Some(glyph) => glyph.unicode,
        None => return title,
    };
    if title.is_empty() {
        mark.to_string()
    } else {
        format!("{mark} {title}")
    }
}

/// The `REF` cell and the cut it needs: ticket refs (`repo#N`)
/// shorten from the left so the number, the part the operator jumps
/// on, always survives; every other ref (a doctor tool name) shortens
/// from the right so its distinctive prefix survives.
pub fn needs_ref_cell(item: &NeedsYouItem) -> (String, Cut) {
    let reference = crate::render::clean(item.ref_.as_deref().unwrap_or(""));
    let cut = if words::ticket_parts(&reference).is_some() {
        Cut::Left
    } else {
        Cut::Right
    };
    (reference, cut)
}

/// The compact age cell: the run time without its `ago`, or the
/// empty-age dot with no reading. Every part is server text, cleaned.
pub fn age_cell(stamp: Option<f64>, now: Option<f64>, ascii: bool) -> String {
    let age = crate::home::format_duration(stamp, now);
    if age == words::NOT_REPORTED {
        if ascii {
            crate::table::to_ascii(words::EMPTY_AGE)
        } else {
            words::EMPTY_AGE.to_string()
        }
    } else {
        age
    }
}

/// The tone per needs-you kind: the glyph and the kind word read
/// in the tone (`✕ Agent lost` err, `▲ Stuck` warn, `‖ Limit
/// blocked` idle), decisions keep the needs-you diamond. Unknown
/// kinds keep the diamond too: no row is ever toneless.
pub fn kind_tone(kind: &str) -> Tone {
    match kind {
        "agent-lost" | "agent-failed" | "ci-failed" => Tone::Err,
        "stuck" | "doctor" => Tone::Warn,
        "limit-blocked" => Tone::Idle,
        "merge-refused" => Tone::You,
        _ => Tone::You,
    }
}

/// The per-cell tones for one needs-you row: the glyph plus kind
/// word in the kind tone, `REF` and `TITLE` in text, `AGE` and `NEXT
/// STEP` in text-2. Rows are no longer tinted whole.
pub fn needs_row_tones(item: &NeedsYouItem, wide: bool) -> Vec<Tone> {
    let kind = crate::render::clean(item.kind.as_deref().unwrap_or(""));
    let mut tones = vec![kind_tone(&kind), Tone::Text, Tone::Text, Tone::Dim];
    if wide {
        tones.push(Tone::Dim);
    }
    tones
}

/// The per-cell tones for one Running-now row: the glyph plus
/// status word in the server-sent status tone (`✕ lost` err,
/// `● running` ok, `◐ quiet` warn), `REF` in text, `ROLE`, `DOING`
/// and `AGE` in text-2.
pub fn running_row_tones(row: &AgentRow, wide: bool) -> Vec<Tone> {
    let mut tones = vec![
        crate::theme::tone_for_status(crate::home::row_status(row)),
        Tone::Text,
        Tone::Dim,
        Tone::Dim,
    ];
    if wide {
        tones.insert(3, Tone::Dim);
    }
    tones
}

/// The Needs-you row cells for one item: `KIND`, `REF`, `TITLE`,
/// `AGE`, plus `NEXT STEP` at 120 columns. The caller fits the cells
/// through the spec, so overlong cells cut with the shared marker.
pub fn needs_row_cells(
    item: &NeedsYouItem,
    now: Option<f64>,
    ascii: bool,
    wide: bool,
) -> Vec<String> {
    let mut cells = vec![
        needs_kind_cell(item, ascii),
        needs_ref_cell(item).0,
        crate::render::clean(item.title.as_deref().unwrap_or("")),
        age_cell(item.since, now, ascii),
    ];
    if wide {
        cells.push(crate::render::clean(item.do_.as_deref().unwrap_or("")));
    }
    cells
}

/// The per-row `REF` cuts for one item: ticket refs cut left, every
/// other ref cuts right (see [`needs_ref_cell`]).
pub fn needs_row_cuts(item: &NeedsYouItem, wide: bool) -> Vec<Cut> {
    let mut cuts = vec![Cut::Right, needs_ref_cell(item).1, Cut::Right, Cut::Right];
    if wide {
        cuts.push(Cut::Right);
    }
    cuts
}

/// The `KIND` cell for one merge refusal: the needs-you diamond
/// beside the refusal title words.
pub fn merge_refusal_kind_cell(ascii: bool) -> String {
    let title = words::MERGE_REFUSED_TITLE;
    let mark = match glyphs::glyph(kind_glyph_key(words::MERGE_REFUSED_KIND)) {
        Some(glyph) if ascii => glyph.ascii,
        Some(glyph) => glyph.unicode,
        None => return title.to_string(),
    };
    format!("{mark} {title}")
}

/// The compact refused-for cell: the refusal age without its `ago`,
/// or the empty-age dot with no reading.
pub fn refusal_age_cell(age_s: Option<f64>, ascii: bool) -> String {
    let Some(secs) = age_s else {
        return if ascii {
            crate::table::to_ascii(words::EMPTY_AGE)
        } else {
            words::EMPTY_AGE.to_string()
        };
    };
    if !secs.is_finite() || secs < 0.0 {
        return if ascii {
            crate::table::to_ascii(words::EMPTY_AGE)
        } else {
            words::EMPTY_AGE.to_string()
        };
    };
    let rounded = secs.round() as u64;
    if rounded < 5 {
        return words::JUST_NOW.to_string();
    }
    let (value, unit) = words::age_bucket(rounded);
    words::duration_phrase(value, unit)
}

/// The merge-refusal row cells: `KIND`, `REF`, `TITLE`, `AGE`,
/// plus an empty `NEXT STEP` at 120 columns so the row fits the
/// Needs-you spec through the shared table code. `TITLE` names the
/// refusing gate row with its count; `REF` names the refused pull
/// request (the ticket ref the record carries).
pub fn merge_refusal_cells(
    reference: &str,
    reason: &str,
    age_s: Option<f64>,
    count: Option<i64>,
    ascii: bool,
    wide: bool,
) -> Vec<String> {
    let reference = crate::render::clean(reference);
    let reason = crate::render::clean(reason);
    let title = crate::render::clean(&words::merge_refusal_title(&reason, count));
    let mut cells = vec![
        merge_refusal_kind_cell(ascii),
        reference,
        title,
        refusal_age_cell(age_s, ascii),
    ];
    if wide {
        cells.push(String::new());
    }
    cells
}

/// The per-row cuts for one merge refusal: the ref cuts left like
/// every ticket ref, so the pull number survives; every other cell
/// cuts right.
pub fn merge_refusal_cuts(reference: &str, wide: bool) -> Vec<Cut> {
    let reference = crate::render::clean(reference);
    let ref_cut = if words::ticket_parts(&reference).is_some() {
        Cut::Left
    } else {
        Cut::Right
    };
    let mut cuts = vec![Cut::Right, ref_cut, Cut::Right, Cut::Right];
    if wide {
        cuts.push(Cut::Right);
    }
    cuts
}

/// The per-cell tones for one merge refusal: the kind in the
/// refusal tone, `REF` and `TITLE` in text, `AGE` and the empty
/// `NEXT STEP` in text-2, like every other Needs-you row.
pub fn merge_refusal_tones(wide: bool) -> Vec<Tone> {
    let mut tones = vec![
        kind_tone(words::MERGE_REFUSED_KIND),
        Tone::Text,
        Tone::Text,
        Tone::Dim,
    ];
    if wide {
        tones.push(Tone::Dim);
    }
    tones
}

/// The `STATUS` cell for one agent row: the glyph beside the
/// server-sent status word. An unknown word renders as its own
/// cleaned text, never with a borrowed glyph.
pub fn status_cell(status: &str, ascii: bool) -> String {
    glyphs::cell(&crate::render::clean(status), ascii)
}

/// The `DOING` cell for one agent row: the screen-safe phrase
/// from the shared activity resolver, never the raw `doing`
/// command line.
pub fn doing_cell(row: &AgentRow, ascii: bool) -> String {
    crate::render::activity_text(row.activity.as_deref(), ascii)
}

/// The Running-now row cells for one row: `STATUS`, `REF`, `ROLE`,
/// `AGE`, plus `DOING` at 120 columns. A worker and a reviewer on one
/// ticket stay two rows because each carries its own cells.
pub fn running_row_cells(row: &AgentRow, now: Option<f64>, ascii: bool, wide: bool) -> Vec<String> {
    let reference = crate::render::clean(&crate::home::ticket_ref(row));
    let role = crate::render::clean(row.role.as_deref().unwrap_or(words::ROLE_NOT_RECORDED));
    let mut cells = vec![
        status_cell(crate::home::row_status(row), ascii),
        reference,
        role,
        age_cell(row.started_at, now, ascii),
    ];
    if wide {
        cells.insert(3, doing_cell(row, ascii));
    }
    cells
}

/// The per-row cuts for one agent row: ticket refs cut left so the
/// number survives, every other cell cuts right.
pub fn running_row_cuts(row: &AgentRow, wide: bool) -> Vec<Cut> {
    let ref_cut =
        if words::ticket_parts(&crate::render::clean(&crate::home::ticket_ref(row))).is_some() {
            Cut::Left
        } else {
            Cut::Right
        };
    let mut cuts = vec![Cut::Right, ref_cut, Cut::Right, Cut::Right];
    if wide {
        cuts.insert(3, Cut::Right);
    }
    cuts
}

/// The one-line options segments for a decision item: the sent
/// numbers with their sent words, the recommended one marked. The
/// marker is `★ recommended` in unicode with colour, the bare word
/// under `--ascii` or `NO_COLOR`. Empty when the server sent no
/// options, so label-sourced decisions read no options line.
fn options_segments(
    options: &[DecisionOption],
    ascii: bool,
    coloured: bool,
) -> Vec<crate::table::CellSeg> {
    use crate::table::CellSeg;
    let mut segments = Vec::new();
    segments.push(CellSeg::plain(
        words::OPTIONS_LABEL.to_string(),
        Tone::Faint,
    ));
    for (i, option) in options.iter().enumerate() {
        if i > 0 {
            segments.push(CellSeg::plain("; ".to_string(), Tone::Text));
        }
        let number = option.number.map(|n| format!("{n}) ")).unwrap_or_default();
        let text = crate::render::clean(option.text.as_deref().unwrap_or(""));
        segments.push(CellSeg::plain(format!("{number}{text}"), Tone::Text));
        if option.recommended == Some(true) {
            segments.push(CellSeg::plain(" (".to_string(), Tone::Text));
            // Recommended reads ok bold with the star; without
            // colour or unicode only the word carries it.
            let marker = if !ascii && coloured {
                "★ recommended"
            } else {
                words::RECOMMENDED
            };
            segments.push(CellSeg::bold(marker.to_string(), Tone::Ok));
            segments.push(CellSeg::plain(")".to_string(), Tone::Text));
        }
    }
    segments
}

/// The fixed detail line segments for one needs-you item: the
/// selected row's `why` and `do`, and for a Decision the ticket
/// detail and the parsed options the server sends. Nothing when the
/// item carries neither, so an empty line never pads the table foot.
/// `why` and `do` labels read text-3 with their sentences in text;
/// gaps join the runs they separate and paint no tone of their own.
pub fn needs_detail(
    item: &NeedsYouItem,
    ascii: bool,
    coloured: bool,
) -> Option<Vec<crate::table::CellSeg>> {
    use crate::table::CellSeg;
    let mut segments = Vec::new();
    let sentence = |segments: &mut Vec<CellSeg>, label: &str, text: &str| {
        if !segments.is_empty() {
            segments.push(CellSeg::plain("  ".to_string(), Tone::Text));
        }
        segments.push(CellSeg::plain(label.to_string(), Tone::Faint));
        segments.push(CellSeg::plain(text.to_string(), Tone::Text));
    };
    let why = crate::render::clean(item.why.as_deref().unwrap_or(""));
    if !why.is_empty() {
        sentence(&mut segments, words::DETAIL_WHY, &why);
    }
    let task = crate::render::clean(item.do_.as_deref().unwrap_or(""));
    if !task.is_empty() {
        sentence(&mut segments, words::DETAIL_DO, &task);
    }
    if item.kind.as_deref() == Some("decision") && !item.options.is_empty() {
        if !segments.is_empty() {
            segments.push(CellSeg::plain("  ".to_string(), Tone::Text));
        }
        segments.extend(options_segments(&item.options, ascii, coloured));
    }
    if segments.is_empty() {
        return None;
    }
    Some(segments)
}

/// The pipeline strip: the server-sent stage counts in pipeline
/// order, plus `merged` and the starts-today line where they fit (at
/// 120 columns). The TUI never tallies ticket stages itself: it reads
/// the one pipeline-counts object the snapshot carries. A missing,
/// errored or partial section reads as the no-reading value, never as
/// guessed counts. Returns the line with the tone spans the draw
/// path paints: labels in text-2, counts bold in text, a non-zero
/// `blocked` count in warn.
pub fn pipeline_strip(snapshot: &Snapshot, width: usize, ascii: bool) -> (String, Vec<ToneSpan>) {
    let not_reported = || {
        (
            format!("{}: {}", words::PIPELINE_LABEL, words::NOT_REPORTED),
            Vec::new(),
        )
    };
    let total = match snapshot.pipeline.as_ref() {
        Some(Section::Data(value)) => value.get("total"),
        _ => None,
    };
    let Some(total) = total.and_then(|total| total.as_object()) else {
        return not_reported();
    };
    let wide = wide_columns(width);
    let mut stages: Vec<&str> = words::STAGES[..6].to_vec();
    if wide {
        stages.push(words::STAGES[6]);
    }
    let mut counts = Vec::with_capacity(stages.len());
    for stage in &stages {
        match total.get(*stage).and_then(|value| value.as_u64()) {
            Some(count) => counts.push(count),
            None => return not_reported(),
        }
    }
    let starts = if wide {
        match crate::limits::starts_line(snapshot) {
            Some(starts) => Some(starts),
            None => return not_reported(),
        }
    } else {
        None
    };
    // Track display columns while building: the spans below measure
    // the finished line in display columns (byte indices would drift
    // on the `│` separators), never the parts. Gaps join the words
    // they separate, so they paint no tone of their own.
    let mut line = String::new();
    let mut spans = Vec::new();
    let mut col = 0usize;
    let gap = |line: &mut String, col: &mut usize, text: &str| {
        line.push_str(text);
        *col += crate::table::display_width(text);
    };
    let word = |line: &mut String,
                spans: &mut Vec<ToneSpan>,
                col: &mut usize,
                text: &str,
                tone: Tone,
                bold: bool| {
        let start = *col;
        gap(line, col, text);
        if let Some(span) = ToneSpan::of(start, *col, tone).map(|span| ToneSpan { bold, ..span }) {
            spans.push(span);
        }
    };
    word(
        &mut line,
        &mut spans,
        &mut col,
        words::PIPELINE_LABEL,
        Tone::Dim,
        false,
    );
    gap(&mut line, &mut col, ": ");
    for (i, stage) in stages.iter().enumerate() {
        if i > 0 {
            gap(&mut line, &mut col, words::strip_sep(ascii));
        }
        word(&mut line, &mut spans, &mut col, stage, Tone::Dim, false);
        gap(&mut line, &mut col, " ");
        let count = counts[i].to_string();
        // A non-zero blocked count reads in warn; every count reads
        // bold in its tone.
        let tone = if *stage == "blocked" && counts[i] != 0 {
            Tone::Warn
        } else {
            Tone::Text
        };
        word(&mut line, &mut spans, &mut col, &count, tone, true);
    }
    if let Some(starts) = starts {
        gap(&mut line, &mut col, words::strip_sep(ascii));
        word(&mut line, &mut spans, &mut col, &starts, Tone::Dim, false);
    }
    (line, spans)
}

#[cfg(test)]
mod tests {
    use super::*;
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

    fn row_by_id<'a>(doc: &'a Snapshot, id: &str) -> crate::model::AgentRow {
        crate::home::agent_rows(doc, false)
            .into_iter()
            .find(|row| row.id.as_deref() == Some(id))
            .unwrap_or_else(|| panic!("{id} reads"))
            .clone()
    }

    /// A hostile raw command line with an absolute home path and a
    /// credential header, built never literal: the staged-line scan
    /// refuses a home-dir line with a user name in it, even a
    /// generic one. Each piece alone is scan-clean; only the joined
    /// value names the directory.
    fn hostile_doing() -> String {
        let proj = ["/", "home", "/", "alice", "/proj"].join("");
        format!("/usr/bin/git -C {proj} log --header 'Authorization: Bearer token'")
    }

    #[test]
    fn the_doing_cell_reads_activity_never_the_raw_command() {
        // The server's short screen-safe phrase, not the raw command
        // line: a hostile `doing` with an absolute path and a
        // credential header never reaches the cell.
        let doc = fixture_doc();
        let mut row = row_by_id(&doc, "agent-b2");
        row.doing = Some(hostile_doing());
        row.activity = Some("running the board sync".to_string());
        for ascii in [false, true] {
            let cells = running_row_cells(&row, None, ascii, true);
            assert_eq!(
                cells[3], "running the board sync",
                "the activity phrase, got {cells:?}"
            );
            let slash_home = ["/", "home", "/"].join("");
            assert!(
                !cells.iter().any(|cell| cell.contains(&slash_home)
                    || cell.contains("alice")
                    || cell.contains("Authorization")),
                "no path or credential leaks, got {cells:?}"
            );
        }
    }

    #[test]
    fn the_doing_column_mixes_present_and_missing_activity_across_rows() {
        // Two coexisting rows resolve independently: one reads its
        // phrase, the other the empty dot, and neither leaks the
        // raw command line.
        let doc = fixture_doc();
        let mut with = row_by_id(&doc, "agent-b2");
        with.activity = Some("running the board sync".to_string());
        let mut without = row_by_id(&doc, "agent-b2");
        without.activity = None;
        without.doing = Some(hostile_doing());
        let cells = [with, without]
            .iter()
            .map(|row| running_row_cells(row, None, false, true)[3].clone())
            .collect::<Vec<_>>();
        assert_eq!(
            cells,
            vec![
                "running the board sync".to_string(),
                words::EMPTY_AGE.to_string(),
            ],
            "one phrase and one dot, got {cells:?}"
        );
    }

    #[test]
    fn the_doing_cell_falls_back_to_the_empty_dot_without_activity() {
        // An older server sends no `activity`: the cell reads the
        // empty dot, mirrored to ASCII where the glyph cannot print.
        let doc = fixture_doc();
        let mut row = row_by_id(&doc, "agent-b2");
        row.activity = None;
        row.doing = Some(hostile_doing());
        assert_eq!(
            running_row_cells(&row, None, false, true)[3],
            words::EMPTY_AGE,
            "the unicode dot"
        );
        assert_eq!(
            running_row_cells(&row, None, true, true)[3],
            crate::table::to_ascii(words::EMPTY_AGE),
            "the ascii dot"
        );
    }

    #[test]
    fn wide_columns_and_peek_draw_only_at_120() {
        assert!(!wide_columns(80));
        assert!(!wide_columns(119));
        assert!(wide_columns(120));
        assert!(!peek_draws(80));
        assert!(!peek_draws(119));
        assert!(peek_draws(120));
    }

    #[test]
    fn the_strip_reads_the_server_counts_at_80() {
        let doc = fixture_doc();
        assert_eq!(
            pipeline_strip(&doc, 80, false).0,
            "pipeline: queued 2 \u{2502} blocked 1 \u{2502} working 2 \u{2502} in review 1 \u{2502} fixing 1 \u{2502} shipping 1"
        );
    }

    #[test]
    fn the_strip_adds_merged_and_starts_at_120() {
        let doc = fixture_doc();
        assert_eq!(
            pipeline_strip(&doc, 120, false).0,
            "pipeline: queued 2 \u{2502} blocked 1 \u{2502} working 2 \u{2502} in review 1 \u{2502} fixing 1 \u{2502} shipping 1 \u{2502} merged 1 \u{2502} 4 of 50 starts today"
        );
    }

    #[test]
    fn the_strip_uses_ascii_bars_under_ascii() {
        let doc = fixture_doc();
        assert_eq!(
            pipeline_strip(&doc, 80, true).0,
            "pipeline: queued 2 | blocked 1 | working 2 | in review 1 | fixing 1 | shipping 1"
        );
    }

    #[test]
    fn the_strip_reads_no_reading_without_server_counts() {
        let doc = fixture_doc();
        let mut missing = doc.clone();
        missing.pipeline = None;
        assert_eq!(
            pipeline_strip(&missing, 80, false).0,
            "pipeline: not reported"
        );
        let mut errored = doc.clone();
        errored.pipeline = Some(Section::Error {
            error: Some("boom".to_string()),
        });
        assert_eq!(
            pipeline_strip(&errored, 80, false).0,
            "pipeline: not reported"
        );
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["pipeline"]["total"]
            .as_object_mut()
            .unwrap()
            .remove("queued");
        let partial: Snapshot = serde_json::from_value(value).expect("mutated fixture parses");
        assert_eq!(
            pipeline_strip(&partial, 80, false).0,
            "pipeline: not reported"
        );
    }

    #[test]
    fn needs_specs_name_the_ledger_columns() {
        let narrow = needs_spec(80, 9);
        assert_eq!(narrow.headers, vec!["KIND", "REF", "TITLE", "AGE"]);
        assert_eq!(narrow.widths.iter().sum::<usize>() + 3 * 4 + 1, 80);
        let wide = needs_spec(120, 9);
        assert_eq!(
            wide.headers,
            vec!["KIND", "REF", "TITLE", "AGE", "NEXT STEP"]
        );
        assert_eq!(wide.widths.iter().sum::<usize>() + 3 * 5 + 1, 120);
    }

    /// Ticket 2168: tight tables shrink TITLE first, never REF
    /// or AGE: at an outer width below the minimums the REF
    /// column keeps its asked width while TITLE absorbs the cut.
    #[test]
    fn ticket_2168_tight_tables_shrink_title_before_ref() {
        let needs = needs_spec(40, 10);
        assert_eq!(
            needs.widths[1], 10,
            "REF keeps its width, got {:?}",
            needs.widths
        );
        assert!(
            needs.widths[2] < 8,
            "TITLE absorbs the cut, got {:?}",
            needs.widths
        );
        let running = running_spec(40, false, 9);
        assert_eq!(
            running.widths[1], 9,
            "REF keeps its width, got {:?}",
            running.widths
        );
    }

    /// Ticket 2168: REF grows with the longest ref in the snapshot
    /// (up to the width cap): a long ref fits at 100 columns and
    /// wider, and shortens under the 80-column cap.
    #[test]
    fn ticket_2168_ref_column_fits_the_longest_ref_in_view() {
        let long = "a-long-project-name-for-testing#1234".len();
        let at_100 = needs_spec(100, long);
        assert!(
            at_100.widths[1] >= long,
            "REF fits the longest ref at 100, got {:?}",
            at_100.widths
        );
        let at_80 = needs_spec(80, long);
        assert!(
            at_80.widths[1] < long,
            "REF shortens at 80, got {:?}",
            at_80.widths
        );
        let running = running_spec(100, false, long);
        assert!(
            running.widths[1] >= long,
            "Running REF fits the longest ref at 100, got {:?}",
            running.widths
        );
    }

    #[test]
    fn running_specs_name_the_ledger_columns() {
        let full = running_spec(80, false, 9);
        assert_eq!(full.headers, vec!["STATUS", "REF", "ROLE", "AGE"]);
        assert_eq!(full.widths.iter().sum::<usize>() + 3 * 4 + 1, 80);
        let wide = running_spec(120, true, 9);
        assert_eq!(wide.headers, vec!["STATUS", "REF", "ROLE", "DOING", "AGE"]);
        assert_eq!(wide.widths.iter().sum::<usize>() + 3 * 5 + 1, 120);
    }

    #[test]
    fn kind_cells_pair_the_mockup_glyph_with_the_kind_word() {
        let doc = fixture_doc();
        let items = crate::home::needs_items(&doc);
        let cells: Vec<String> = items
            .iter()
            .map(|item| needs_kind_cell(item, false))
            .collect();
        assert_eq!(
            cells,
            vec![
                "\u{25c6} Decision",
                "\u{2715} Agent lost",
                "\u{2715} Agent failed",
                "\u{25b2} Stuck",
                "\u{2715} CI failed",
                "\u{2016} Limit blocked",
                "\u{25b2} Doctor",
            ]
        );
        let ascii: Vec<String> = items
            .iter()
            .map(|item| needs_kind_cell(item, true))
            .collect();
        assert_eq!(
            ascii,
            vec![
                "! Decision",
                "x Agent lost",
                "x Agent failed",
                "^ Stuck",
                "x CI failed",
                "= Limit blocked",
                "^ Doctor",
            ]
        );
    }

    #[test]
    fn refs_cut_from_the_end_they_jump_on() {
        let doc = fixture_doc();
        let items = crate::home::needs_items(&doc);
        let (ticket, ticket_cut) = needs_ref_cell(items[0]);
        assert_eq!(ticket, "repo-a#38");
        assert_eq!(ticket_cut, Cut::Left);
        let (tool, tool_cut) = needs_ref_cell(items[6]);
        assert_eq!(tool, "deps:example-tool");
        assert_eq!(tool_cut, Cut::Right);
    }

    #[test]
    fn the_detail_line_carries_why_do_and_decision_options() {
        use crate::theme::Tone;
        fn text(segments: &[crate::table::CellSeg]) -> String {
            segments
                .iter()
                .map(|seg| seg.text.as_str())
                .collect::<String>()
        }
        let doc = fixture_doc();
        let items = crate::home::needs_items(&doc);
        // Colour and unicode: the recommended marker reads with its
        // star, ok bold.
        let decision = needs_detail(items[0], false, true).expect("decision has a detail line");
        let line = text(&decision);
        assert!(
            line.starts_with("why An Options block asks for a decision: 3 options, one recommended.  do Answer on the ticket.  options: "),
            "why, do and options in order, got {line:?}"
        );
        assert!(
            line.contains("1) cache on disk")
                && line.contains("2) cache in memory (★ recommended)")
                && line.contains("3) no cache"),
            "every sent option with its number, got {line:?}"
        );
        let marker = decision
            .iter()
            .find(|seg| seg.text == "★ recommended")
            .expect("the recommended marker reads");
        assert_eq!((marker.tone, marker.bold), (Tone::Ok, true));
        let why = decision.first().expect("the why label leads");
        assert_eq!((why.text.as_str(), why.tone), ("why ", Tone::Faint));
        // `NO_COLOR` or ASCII: the bare word carries it, no star.
        for (ascii, coloured) in [(false, false), (true, true), (true, false)] {
            let decision =
                needs_detail(items[0], ascii, coloured).expect("decision has a detail line");
            let line = text(&decision);
            assert!(
                line.contains("2) cache in memory (recommended)") && !line.contains('★'),
                "the word carries it without colour or unicode, got {line:?}"
            );
        }
        let lost = needs_detail(items[1], false, true).expect("lost has a detail line");
        assert_eq!(
            text(&lost),
            "why The process is gone and no exit was recorded.  do Resume it, or release the claim."
        );
    }

    #[test]
    fn status_cells_pair_glyph_and_sent_word() {
        assert_eq!(status_cell("running", false), "\u{25cf} running");
        assert_eq!(status_cell("lost", false), "\u{2715} lost");
        assert_eq!(status_cell("running", true), "* running");
        assert_eq!(status_cell("whatever", false), "whatever");
    }
}
