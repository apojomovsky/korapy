//! Table: display-width math and the ASCII map for the ruled-ledger Home.
//!
//! The ledger Home layout draws every pane as a boxed table with its
//! title in the top border, a header row of column names and an
//! underline. This module is the pure helper that layout builds on:
//! no terminal, no IO, only strings sized by display columns.
//!
//! Every width here counts display columns through `unicode-width`,
//! never `chars().count()`: wide text (two columns per character),
//! combining marks (no columns) and the ambiguous-width glyphs the
//! status cells print (`●◆▲` count one column each) all align, so
//! columns never drift. A terminal in a CJK locale may show those
//! glyphs two columns wide; `--ascii` is the way out, and its map
//! mirrors every box and glyph character one for one (tested to
//! stay pure ASCII).

use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use crate::theme::Tone;

/// The display width of a string in terminal columns.
pub fn display_width(text: &str) -> usize {
    UnicodeWidthStr::width(text)
}

/// Which side of a cell the padding goes on.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Align {
    /// Padding on the right (`STATUS`, titles).
    Left,
    /// Padding on the left (`AGE` numbers).
    Right,
}

/// Which end of a cell the cut marker keeps.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cut {
    /// Keep the start, mark the cut end with `…` (`~` in ASCII):
    /// titles read from the left.
    Right,
    /// Keep the end, mark the cut start with `…` (`~` in ASCII):
    /// refs read from the right, so the number survives
    /// (`…tasks#35`).
    Left,
}

/// Pad a line with spaces out to a column width. Never cuts: the
/// caller truncates first (see [`truncate`]).
pub fn pad_to(line: &str, width: usize) -> String {
    let taken = display_width(line);
    if taken >= width {
        line.to_string()
    } else {
        let mut out = line.to_string();
        out.extend(std::iter::repeat_n(' ', width - taken));
        out
    }
}

/// The cut marker for a truncated cell: the shared ellipsis
/// (`~` in ASCII), so a cut cell never passes as whole. This is the
/// one marker in `render` (see [`crate::render::truncation_mark`]).
pub fn cut_mark(ascii: bool) -> char {
    crate::render::truncation_mark(ascii)
}

/// Truncate text to a column width, marking the cut with the
/// shared marker (`…`, `~` in ASCII): at the end for [`Cut::Right`],
/// at the start for [`Cut::Left`]. Widths count display columns,
/// not characters: a
/// wide character that would overflow the last column is dropped
/// whole. Cuts land on extended grapheme cluster boundaries: a
/// flag pair, a joiner sequence, a base with its variation selector
/// or combining marks keeps or drops whole, so a tight cut never
/// orphans half a flag or a bare base. [`Cut::Right`] keeps the
/// start for titles, [`Cut::Left`] keeps the end for refs.
pub fn truncate(text: &str, max: usize, cut: Cut, ascii: bool) -> String {
    let text = crate::render::clean(text);
    if display_width(text.as_str()) <= max {
        return text;
    }
    if max == 0 {
        return String::new();
    }
    let mark = cut_mark(ascii);
    if max == 1 {
        return mark.to_string();
    }
    // The budget check measures the kept string whole
    // (`display_width`), never a per-cluster sum: an emoji with a
    // variation selector or a zero-width joiner counts what the
    // terminal shows (⚠️ two columns, the family one grapheme two
    // columns), so the cut never splits one or drifts the edge.
    // Iteration rides extended grapheme clusters, so a flag pair, a
    // joiner sequence or a base with its marks keeps or drops whole.
    match cut {
        Cut::Right => {
            let mut out = String::new();
            for cluster in text.graphemes(true) {
                out.push_str(cluster);
                if display_width(out.as_str()) > max - 1 {
                    out.truncate(out.len() - cluster.len());
                    break;
                }
            }
            out.push(mark);
            out
        }
        Cut::Left => {
            let mut out = String::new();
            for cluster in text.graphemes(true).rev() {
                let mut candidate = String::with_capacity(cluster.len() + out.len());
                candidate.push_str(cluster);
                candidate.push_str(&out);
                if display_width(candidate.as_str()) > max - 1 {
                    break;
                }
                out = candidate;
            }
            let mut kept = mark.to_string();
            kept.push_str(&out);
            kept
        }
    }
}

/// One column of a table: how wide it wants to be, how its cells
/// align, which end a cut keeps, and how early it shrinks.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Column {
    /// The header word printed in the header row.
    pub header: String,
    /// The width the column asks for.
    pub size: Size,
    /// Which side the cell padding goes on.
    pub align: Align,
    /// Which end a cut keeps when the cell overflows.
    pub cut: Cut,
    /// Shrink order when the pane narrows: lower drops first, so
    /// the title column (highest) keeps its width longest. Ties
    /// break left to right.
    pub shrink: u8,
}

/// How wide a column asks to be.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Size {
    /// Exactly this many columns when everything fits.
    Fixed(usize),
    /// At least this many columns, never growing.
    Min(usize),
    /// At least `min` columns, sharing every spare column by
    /// `weight` (zero weight takes no spare).
    Flex { min: usize, weight: u16 },
}

/// The minimum width a column claims before shrinking.
fn min_of(size: Size) -> usize {
    match size {
        Size::Fixed(w) | Size::Min(w) => w,
        Size::Flex { min, .. } => min,
    }
}

/// Fit column content widths into an outer table width (including
/// both borders, the padding and the separators: the overhead is
/// `3 * n + 1` for `n` columns). The returned widths always add up
/// with the overhead to exactly `outer` when `outer >= 4 * n + 1`
/// (every column floors at one); below that the widths floor at one
/// and the caller must not render. Surplus over the minimums goes
/// to the flex columns by weight (largest remainder); with no flex
/// appetite it spreads sturdiest-first (reverse shrink order) so
/// the line still fills. Shortage shrinks toward one column in
/// shrink order (lowest [`Column::shrink`] first), so the drop
/// order is stated, not incidental.
pub fn fit_columns(cols: &[Column], outer: usize) -> Vec<usize> {
    let n = cols.len();
    if n == 0 {
        return Vec::new();
    }
    let content = outer.saturating_sub(3 * n + 1);
    let mins: Vec<usize> = cols.iter().map(|c| min_of(c.size)).collect();
    let min_sum: usize = mins.iter().sum();
    if content >= min_sum {
        let mut widths = mins;
        let mut extra = content - min_sum;
        let total_weight: u64 = cols
            .iter()
            .map(|c| match c.size {
                Size::Flex { weight, .. } => u64::from(weight),
                _ => 0,
            })
            .sum();
        let mut remainders: Vec<(usize, u64)> = Vec::new();
        for (i, col) in cols.iter().enumerate() {
            let weight = match col.size {
                Size::Flex { weight, .. } => u64::from(weight),
                _ => 0,
            };
            if weight == 0 {
                continue;
            }
            let num = extra as u64 * weight;
            widths[i] += num.checked_div(total_weight).unwrap_or(0) as usize;
            remainders.push((i, num.checked_rem(total_weight).unwrap_or(0)));
        }
        let given: usize = widths.iter().sum::<usize>() - min_sum;
        extra -= given;
        remainders.sort_by(|a, b| b.1.cmp(&a.1).then(a.0.cmp(&b.0)));
        for (i, _) in remainders {
            if extra == 0 {
                break;
            }
            widths[i] += 1;
            extra -= 1;
        }
        if extra > 0 {
            let mut order: Vec<usize> = (0..n).collect();
            order.sort_by_key(|&i| (std::cmp::Reverse(cols[i].shrink), std::cmp::Reverse(i)));
            let mut k = 0usize;
            while extra > 0 {
                widths[order[k % n]] += 1;
                extra -= 1;
                k += 1;
            }
        }
        widths
    } else {
        let mut widths = mins;
        let mut need = min_sum - content;
        let mut order: Vec<usize> = (0..n).collect();
        order.sort_by_key(|&i| (cols[i].shrink, i));
        for i in order {
            if need == 0 {
                break;
            }
            let take = widths[i].saturating_sub(1).min(need);
            widths[i] -= take;
            need -= take;
        }
        widths
    }
}

/// Render each cell to its column width: truncate on overflow (see
/// [`truncate`]), then pad to the width (see [`Align`]). Returns
/// the cells, so the caller can join them or test them apart from
/// any border.
pub fn fit_cells(
    cells: &[&str],
    widths: &[usize],
    aligns: &[Align],
    cuts: &[Cut],
    ascii: bool,
) -> Vec<String> {
    assert_eq!(cells.len(), widths.len(), "cells and widths align");
    assert_eq!(cells.len(), aligns.len(), "cells and aligns align");
    assert_eq!(cells.len(), cuts.len(), "cells and cuts align");
    cells
        .iter()
        .enumerate()
        .map(|(i, cell)| {
            let cut = truncate(cell, widths[i], cuts[i], ascii);
            let taken = display_width(cut.as_str());
            if taken >= widths[i] {
                return cut;
            }
            let pad = widths[i] - taken;
            match aligns[i] {
                Align::Left => {
                    let mut out = cut;
                    out.extend(std::iter::repeat_n(' ', pad));
                    out
                }
                Align::Right => {
                    let mut out = String::new();
                    out.extend(std::iter::repeat_n(' ', pad));
                    out.push_str(cut.as_str());
                    out
                }
            }
        })
        .collect()
}

/// One tone span over a finished line: the display-column range
/// `[start, end)` with its tone, plus whether it reads bold in that
/// tone (counts, keys, the recommended marker). The table helper
/// measures every range (never the painter), so a span never drifts
/// off its text; the painter clips ranges to the drawn width.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ToneSpan {
    /// The first display column the tone covers.
    pub start: usize,
    /// One past the last display column the tone covers.
    pub end: usize,
    /// The tone to paint.
    pub tone: Tone,
    /// Whether the span reads bold in its tone.
    pub bold: bool,
}

/// One toned run of cell text: what the caller hands
/// [`body_row_spans`] per cell, in order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CellSeg {
    /// The run's text.
    pub text: String,
    /// The tone to paint it.
    pub tone: Tone,
    /// Whether the run reads bold in its tone (counts, keys, the
    /// recommended marker).
    pub bold: bool,
}

impl CellSeg {
    /// One plain run: no bold.
    pub fn plain(text: String, tone: Tone) -> Self {
        CellSeg {
            text,
            tone,
            bold: false,
        }
    }

    /// One bold run in its tone.
    pub fn bold(text: String, tone: Tone) -> Self {
        CellSeg {
            text,
            tone,
            bold: true,
        }
    }
}

impl ToneSpan {
    /// One tone span, or `None` when the range is empty: no span
    /// ever covers nothing.
    pub fn of(start: usize, end: usize, tone: Tone) -> Option<Self> {
        if start >= end {
            None
        } else {
            Some(ToneSpan {
                start,
                end,
                tone,
                bold: false,
            })
        }
    }

    /// The same span reading bold in its tone.
    pub fn bold(mut self) -> Self {
        self.bold = true;
        self
    }
}

/// One rule line as characters: the left edge, per-segment fill
/// runs of `width + 2` (one padding column each side) joined by
/// the mid junction, and the right edge.
fn rule_chars(
    left: char,
    mid: &[char],
    right: char,
    fills: &[char],
    widths: &[usize],
) -> Vec<char> {
    assert!(!widths.is_empty(), "a table has at least one column");
    assert_eq!(widths.len(), fills.len(), "widths and fills align");
    assert!(
        mid.len() + 1 >= widths.len() || widths.len() <= 1,
        "enough mid junctions"
    );
    let mut out = vec![left];
    for (i, width) in widths.iter().enumerate() {
        out.extend(std::iter::repeat_n(fills[i], width + 2));
        if i + 1 == widths.len() {
            out.push(right);
        } else {
            out.push(mid[i % mid.len().max(1)]);
        }
    }
    out
}

/// The char index where each segment's fill starts (right after its
/// left edge or junction).
fn segment_starts(widths: &[usize]) -> Vec<usize> {
    let mut starts = Vec::with_capacity(widths.len());
    let mut at = 1usize;
    for width in widths {
        starts.push(at);
        at += width + 2 + 1;
    }
    starts
}

/// Overlay `─ {label} ` at the start of a segment, truncated to
/// what fits before `limit` (an exclusive char index: the caller
/// caps it at the next labelled segment's start minus one rule
/// cell, so a label never overwrites the next label, and left pair
/// labels at the shared junction). A junction the label reaches
/// inside its cap is skipped (the label wins); an empty label, or
/// no room for even one character, leaves the dashes alone. Every
/// width counts display columns of the whole string, so an emoji
/// with a variation selector or joiner never panics, never splits
/// and never moves the right edge. Returns the change in character
/// count (so callers overlaying several labels left to right can
/// shift the later starts past it) with the display-column range of
/// the label's own text for the tone spans the draw path paints.
fn overlay_label(
    line: &mut Vec<char>,
    start: usize,
    limit: usize,
    label: &str,
    fill: char,
    ascii: bool,
) -> (isize, Option<(usize, usize)>) {
    if label.is_empty() || start >= line.len() {
        return (0, None);
    }
    let limit = limit.min(line.len().saturating_sub(1)).max(start);
    // Display columns from `start` to the cap, measured on the
    // whole string: the line may already carry an emoji from an
    // earlier overlay, whose per-character sum is not its width.
    let available: usize = display_width(line[start..limit].iter().collect::<String>().as_str());
    let kept = truncate(label, available.saturating_sub(3), Cut::Right, ascii);
    if kept.is_empty() {
        return (0, None);
    }
    let mut prefix = String::new();
    prefix.push(fill);
    prefix.push(' ');
    prefix.push_str(&kept);
    prefix.push(' ');
    let span = display_width(prefix.as_str()).min(available);
    // Drain whole extended grapheme clusters (a flag pair, a
    // joiner sequence, a base with its marks) up to `span` columns,
    // measured whole. A cluster straddling the boundary stays put
    // (an earlier wide label can spill into this segment); `taken`
    // then lands short of `span` and the insert below covers exactly
    // what was drained, so the right edge never moves.
    let window: String = line[start..limit].iter().collect();
    let mut end = start;
    let mut drained = String::new();
    for cluster in window.graphemes(true) {
        let mut tentative = drained.clone();
        tentative.push_str(cluster);
        if display_width(tentative.as_str()) > span {
            break;
        }
        drained = tentative;
        end += cluster.chars().count();
    }
    let taken = display_width(drained.as_str());
    // Keep whole clusters of the prefix up to what was drained,
    // so a short drain never splits the label's own emoji.
    let mut piece = String::new();
    for cluster in prefix.graphemes(true) {
        let mut tentative = piece.clone();
        tentative.push_str(cluster);
        if display_width(tentative.as_str()) > taken {
            break;
        }
        piece = tentative;
    }
    let used = display_width(piece.as_str());
    let old_len = line.len();
    let mut insert: Vec<char> = piece.chars().collect();
    insert.extend(std::iter::repeat_n(fill, taken - used));
    line.splice(start..end, insert);
    let shift = line.len() as isize - old_len as isize;
    // The label's own text sits past the leading fill and space the
    // overlay writes; the trailing space and any fill padding stay
    // the border's tone. A short drain may cut the text itself, so
    // the mark covers only the kept chars the piece really holds.
    let mark = piece
        .strip_prefix(&format!("{fill} "))
        .map(|after| {
            let kept_chars: Vec<char> = kept.chars().collect();
            let covered = after
                .chars()
                .zip(kept_chars.iter())
                .take_while(|(a, b)| a == *b)
                .count();
            let from = col_of(line, start + 2);
            let to = col_of(line, start + 2 + covered);
            (from, to)
        })
        .filter(|(from, to)| from < to);
    (shift, mark)
}

/// The top border with the table title in it
/// (`┌─ Needs you (7) ┬───┐`, `+-- ... --+` in ASCII). A focused
/// table draws heavy (`┏━┳━┓`, `+==+` in ASCII); an unfocused one
/// draws thin. An empty column list draws the bare edge pair
/// (`┌┐`, `++`): a pane with nothing to show still frames. Returns
/// the line with the display-column range of the title's own text
/// (the tone span the draw path paints) when the title reads.
pub fn top_border(
    title: &str,
    widths: &[usize],
    heavy: bool,
    ascii: bool,
) -> (String, Vec<(usize, usize)>) {
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', if heavy { '=' } else { '-' })
    } else if heavy {
        ('┏', '┳', '┓', '━')
    } else {
        ('┌', '┬', '┐', '─')
    };
    if widths.is_empty() {
        return (format!("{left}{right}"), Vec::new());
    }
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left, &mids, right, &fills, widths);
    let starts = segment_starts(widths);
    let mut marks = Vec::new();
    if let Some(&start) = starts.first() {
        // Keep one fill before every junction (ticket 1547): a title
        // ending exactly on a junction would otherwise touch it
        // (`┌─ Needs you (39) ┬`), so its trailing space is promoted
        // to a fill below. A fitting title spans freely and keeps its
        // fills; a single segment has no junction to keep.
        let limit = line.len().saturating_sub(1);
        let (shift, mark) = overlay_label(&mut line, start, limit, title, fill, ascii);
        promote_touching_fill(&mut line, &starts, shift, mid, fill);
        marks.extend(mark);
    }
    (line.iter().collect(), marks)
}

/// Promote a label's touching space to a fill: when a title ends
/// exactly at a junction, its trailing space would read as touching
/// (`┌─ Needs you (39) ┬`), so the space becomes a fill instead.
/// Only exact fits change: short titles never reach, and a junction
/// a spanning label overwrote is gone by now. `shift` is the
/// overlay's own character-count change, so a double-width title
/// (emoji) that moved the junction still promotes: a junction
/// right of the overlay rides the same shift, while a drained one
/// lands inside the new text and fails the check below.
fn promote_touching_fill(line: &mut [char], starts: &[usize], shift: isize, mid: char, fill: char) {
    for start in starts.iter().skip(1) {
        promote_one_touching_fill(line, start.saturating_sub(1), shift, mid, fill);
    }
}

/// Promote the space before one junction to a fill when the
/// junction still reads there: a no-op for short titles (no space
/// before the junction) and for junctions a spanning label
/// overwrote (no junction at the shifted index).
fn promote_one_touching_fill(
    line: &mut [char],
    junction_col: usize,
    shift: isize,
    mid: char,
    fill: char,
) {
    let junction = junction_col.saturating_add_signed(shift);
    if junction < line.len() && line[junction] == mid && junction > 0 && line[junction - 1] == ' ' {
        line[junction - 1] = fill;
    }
}

/// Overlay one label per leading segment, shifting each later
/// start past the character-count change the earlier overlays made
/// (a wide label is fewer chars than the columns it covers). Each
/// label is capped at the next non-empty label's segment start
/// minus one rule cell, so a long label cuts with `…` instead of
/// overwriting the next label; the last label runs to the edge.
/// Returns the display-column range of every label's text (the tone
/// spans the draw path paints), in label order.
fn overlay_labels(
    line: &mut Vec<char>,
    starts: &[usize],
    labels: &[&str],
    fill: char,
    ascii: bool,
) -> Vec<(usize, usize)> {
    let mut shift = 0isize;
    let mut marks = Vec::new();
    for k in 0..labels.len() {
        let at = starts[k].saturating_add_signed(shift);
        let mut cap = line.len().saturating_sub(1);
        for j in (k + 1)..labels.len() {
            if !labels[j].is_empty() {
                cap = starts[j].saturating_add_signed(shift).saturating_sub(1);
                break;
            }
        }
        let (moved, mark) = overlay_label(line, at, cap.max(at), labels[k], fill, ascii);
        shift += moved;
        if let Some(mark) = mark {
            marks.push(mark);
        }
    }
    marks
}

/// The display column where char index `at` lands: the width of
/// everything before it, measured whole.
fn col_of(line: &[char], at: usize) -> usize {
    display_width(
        line[..at.min(line.len())]
            .iter()
            .collect::<String>()
            .as_str(),
    )
}

/// The attached top border: a full-width table opening directly
/// under another table's detail line, sharing that row with it
/// (`├─ Peek ─┤`, `+--+` in ASCII). Column junctions stay `┬`
/// (`+`), the way the detached [`top_border`] draws them; only the
/// edges change, so a stacked ledger reads as one ruled surface. A
/// focused pane draws heavy (`┝━┳━┥`, `+==+`); an unfocused one
/// draws thin. Returns the line with the title's own text range.
pub fn top_border_attached(
    title: &str,
    widths: &[usize],
    heavy: bool,
    ascii: bool,
) -> (String, Vec<(usize, usize)>) {
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', if heavy { '=' } else { '-' })
    } else if heavy {
        ('┝', '┳', '┥', '━')
    } else {
        ('├', '┬', '┤', '─')
    };
    if widths.is_empty() {
        return (format!("{left}{right}"), Vec::new());
    }
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left, &mids, right, &fills, widths);
    let starts = segment_starts(widths);
    let mut marks = Vec::new();
    if let Some(&start) = starts.first() {
        let limit = line.len().saturating_sub(1);
        let (_, mark) = overlay_label(&mut line, start, limit, title, fill, ascii);
        marks.extend(mark);
    }
    (line.iter().collect(), marks)
}

/// Stamp the shared junction onto an attached top border: the
/// display column where the pair above splits reads `┴` (`+` in
/// ASCII), so the joining row closes the pair it opens under.
/// Title text wins: a title reaching the column keeps its
/// character and the junction yields, so the stamp never corrupts
/// text. Any other column passes through untouched. A heavy
/// attached top stamps `┻`, closing heavy fills.
pub fn stamp_junction(line: &str, column: usize, heavy: bool, ascii: bool) -> String {
    use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};
    if UnicodeWidthStr::width(line) <= column {
        return line.to_string();
    }
    let mut chars: Vec<char> = line.chars().collect();
    let mut taken = 0usize;
    for (index, &ch) in chars.iter().enumerate() {
        let width = UnicodeWidthChar::width(ch).unwrap_or(0);
        if taken == column {
            let stamped = if ascii {
                '+'
            } else if heavy {
                '┻'
            } else {
                '┴'
            };
            if (ch == '─' || ch == '━' || ch == '-' || ch == '=') && width == 1 {
                chars[index] = stamped;
            }
            break;
        }
        if taken + width > column {
            return line.to_string();
        }
        taken += width;
    }
    chars.iter().collect()
}

/// The header row of column names (`│ KIND │ REF │`, `|` in
/// ASCII). Headers cut right on overflow; they are short words by
/// construction. An empty column list draws the bare edge pair
/// (`││`, `||`).
pub fn header_row(headers: &[&str], widths: &[usize], aligns: &[Align], ascii: bool) -> String {
    assert_eq!(headers.len(), widths.len(), "headers and widths align");
    assert_eq!(headers.len(), aligns.len(), "headers and aligns align");
    let edge = if ascii { '|' } else { '│' };
    if headers.is_empty() {
        return format!("{edge}{edge}");
    }
    let cuts = vec![Cut::Right; headers.len()];
    let cells = fit_cells(headers, widths, aligns, &cuts, ascii);
    let mut out = String::new();
    out.push(edge);
    for cell in &cells {
        out.push(' ');
        out.push_str(cell);
        out.push(' ');
        out.push(edge);
    }
    out
}

/// The underline below the header: thin (`├─┴─┤`, `+--+` in ASCII)
/// for every unfocused pane, heavy (`┝━┷━┥`, `+==+` in ASCII) for
/// the one focused pane. The heavy underline is the one focus
/// rule, so exactly one table per screen draws it. Body rows carry
/// no column rules, so the thin underline closes each column with
/// `┴` instead of repeating the top border's `┬`.
pub fn underline(widths: &[usize], heavy: bool, ascii: bool) -> String {
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', if heavy { '=' } else { '-' })
    } else if heavy {
        ('┝', '┷', '┥', '━')
    } else {
        ('├', '┴', '┤', '─')
    };
    if widths.is_empty() {
        return format!("{left}{right}");
    }
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    rule_chars(left, &mids, right, &fills, widths)
        .iter()
        .collect()
}

/// One body row: cells whitespace-aligned between the edges, so
/// the screen stays calm. Body rows carry no column rules; the
/// cells join with three spaces, the same columns the header's
/// ` │ ` separators take, so body text lines up under the header
/// words. An empty column list draws the bare edge pair (`││`,
/// `||`).
pub fn body_row(
    cells: &[&str],
    widths: &[usize],
    aligns: &[Align],
    cuts: &[Cut],
    ascii: bool,
) -> String {
    assert_eq!(cells.len(), widths.len(), "cells and widths align");
    assert_eq!(cells.len(), aligns.len(), "cells and aligns align");
    assert_eq!(cells.len(), cuts.len(), "cells and cuts align");
    let edge = if ascii { '|' } else { '│' };
    if cells.is_empty() {
        return format!("{edge}{edge}");
    }
    let fitted = fit_cells(cells, widths, aligns, cuts, ascii);
    let mut out = String::new();
    out.push(edge);
    out.push(' ');
    for (i, cell) in fitted.iter().enumerate() {
        if i > 0 {
            // Three spaces: the same columns the header's ` │ `
            // separators take, written out so the join stays a
            // formatting detail, not a scanned `.join` read.
            out.push_str("   ");
        }
        out.push_str(cell);
    }
    out.push(' ');
    out.push(edge);
    out
}

/// The display-column offset where cell `index` starts in a finished
/// `body_row` line: the edge, one padding column, then each earlier
/// cell with its three-space separator.
fn cell_offset(widths: &[usize], index: usize) -> usize {
    2 + widths.iter().take(index).map(|w| w + 3).sum::<usize>()
}

/// One body row from tone segments: cells as [`CellSeg`] runs,
/// fitted and joined exactly like [`body_row`], with the tone span
/// of every run measured in display columns. Truncation clips spans
/// with the text (a cut run keeps its tone and bold); padding
/// columns carry no tone. `Cut::Left` cells must carry one tone: a
/// left cut keeps the tail, whose segments no longer align, so the
/// whole fitted cell reads the tail tone (every such cell is
/// single-tone).
pub fn body_row_spans(
    cells: &[Vec<CellSeg>],
    widths: &[usize],
    aligns: &[Align],
    cuts: &[Cut],
    ascii: bool,
) -> (String, Vec<ToneSpan>) {
    assert_eq!(cells.len(), widths.len(), "cells and widths align");
    let plain: Vec<String> = cells
        .iter()
        .map(|segments| {
            segments
                .iter()
                .map(|seg| seg.text.as_str())
                .collect::<String>()
        })
        .collect();
    let refs: Vec<&str> = plain.iter().map(String::as_str).collect();
    let fitted = fit_cells(&refs, widths, aligns, cuts, ascii);
    let mut spans = Vec::new();
    for (i, segments) in cells.iter().enumerate() {
        let kept = truncate(plain[i].as_str(), widths[i], cuts[i], ascii);
        let kept_width = display_width(kept.as_str());
        let offset = cell_offset(widths, i);
        if cuts[i] == Cut::Left && display_width(plain[i].as_str()) > widths[i] {
            // A left cut keeps the tail: re-aligning segments is
            // guesswork, so the fitted cell reads the tail tone.
            if let Some(seg) = segments.last() {
                let start = match aligns[i] {
                    Align::Left => offset,
                    Align::Right => offset + widths[i].saturating_sub(kept_width),
                };
                if let Some(span) =
                    ToneSpan::of(start, start + kept_width, seg.tone).map(|span| ToneSpan {
                        bold: seg.bold,
                        ..span
                    })
                {
                    spans.push(span);
                }
            }
            continue;
        }
        let text_at = match aligns[i] {
            Align::Left => offset,
            Align::Right => offset + widths[i].saturating_sub(kept_width),
        };
        let mut at = text_at;
        let end = text_at + kept_width;
        for seg in segments {
            let run = display_width(seg.text.as_str());
            // Whitespace gaps join the runs they separate: they
            // advance the columns but paint no tone of their own.
            if seg.text.trim().is_empty() {
                at += run;
                continue;
            }
            let span_end = (at + run).min(end);
            if let Some(span) = ToneSpan::of(at, span_end, seg.tone).map(|span| ToneSpan {
                bold: seg.bold,
                ..span
            }) {
                spans.push(span);
            }
            at += run;
            if at >= end {
                break;
            }
        }
    }
    let edge = if ascii { '|' } else { '│' };
    let mut line = String::new();
    line.push(edge);
    line.push(' ');
    for (i, cell) in fitted.iter().enumerate() {
        if i > 0 {
            line.push_str("   ");
        }
        line.push_str(cell);
    }
    line.push(' ');
    line.push(edge);
    (line, spans)
}

/// The bottom border with a label per leading segment
/// (`└─ ○ 1 ended, za to unfold ─── 1 more ───┘`): label `k` rides
/// in segment `k`, so a two-table pair names each side. Fewer
/// labels than segments leaves the rest plain dashes. The border
/// itself is plain (no mid junctions): body rows carry no column
/// rules, so only the labels mark the segments. A focused table
/// closes heavy (`┗━━┛`, `+==+`); an unfocused one closes thin.
/// Returns the line with every label's own text range.
pub fn bottom_border(
    labels: &[&str],
    widths: &[usize],
    heavy: bool,
    ascii: bool,
) -> (String, Vec<(usize, usize)>) {
    assert!(
        labels.len() <= widths.len(),
        "at most one label per segment"
    );
    let (left, right, fill) = if ascii {
        ('+', '+', if heavy { '=' } else { '-' })
    } else if heavy {
        ('┗', '┛', '━')
    } else {
        ('└', '┘', '─')
    };
    if widths.is_empty() {
        return (format!("{left}{right}"), Vec::new());
    }
    let mids = vec![fill; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left, &mids, right, &fills, widths);
    let starts = segment_starts(widths);
    let marks = overlay_labels(&mut line, &starts, labels, fill, ascii);
    (line.iter().collect(), marks)
}

/// The shared junction column of a two-table side-by-side join:
/// the two tables render at their own widths, then share one
/// border column, so the pair reads as one ledger
/// (`├─ Running now ─┬─ Limits ─┤`). The joined line is one
/// column narrower than the two widths added.
fn joined_widths(left: &[usize], right: &[usize]) -> (Vec<usize>, usize) {
    assert!(!left.is_empty(), "the left table has a column");
    assert!(!right.is_empty(), "the right table has a column");
    let mut widths = left.to_vec();
    widths.extend(right.iter());
    let shared = left.len() - 1;
    (widths, shared)
}

/// The pair top border with a title per side. `attached` sits the
/// pair below another table (`├`/`┤` edges); detached it opens the
/// screen (`┌`/`┐`). Each side draws its own heaviness (the focused
/// side heavy, the other thin, like the pair underline); the shared
/// junction is heavy only when both sides are. Returns the line
/// with each side's title text range.
#[allow(clippy::too_many_arguments)]
pub fn pair_top(
    left_title: &str,
    left: &[usize],
    right_title: &str,
    right: &[usize],
    attached: bool,
    left_heavy: bool,
    right_heavy: bool,
    ascii: bool,
) -> (String, Vec<(usize, usize)>) {
    let (widths, shared) = joined_widths(left, right);
    let (left_edge, right_edge) = if ascii {
        ('+', '+')
    } else if attached {
        (
            if left_heavy { '┝' } else { '├' },
            if right_heavy { '┥' } else { '┤' },
        )
    } else {
        (
            if left_heavy { '┏' } else { '┌' },
            if right_heavy { '┓' } else { '┐' },
        )
    };
    let mut mids = Vec::with_capacity(widths.len().max(1));
    for i in 0..widths.len().max(1) {
        let heavy = if i < left.len() {
            left_heavy
        } else {
            right_heavy
        };
        mids.push(if i == shared {
            if ascii {
                '+'
            } else if left_heavy && right_heavy {
                '┳'
            } else {
                '┬'
            }
        } else if ascii {
            '+'
        } else if heavy {
            '┳'
        } else {
            '┬'
        });
    }
    let mut fills = Vec::with_capacity(widths.len());
    for i in 0..widths.len() {
        let heavy = if i < left.len() {
            left_heavy
        } else {
            right_heavy
        };
        fills.push(if ascii {
            if heavy {
                '='
            } else {
                '-'
            }
        } else if heavy {
            '━'
        } else {
            '─'
        });
    }
    let mut line = rule_chars(left_edge, &mids, right_edge, &fills, &widths);
    let starts = segment_starts(&widths);
    // The left title never invades the right side: it caps at the
    // first right segment's start minus one rule cell (the shared
    // junction survives), cutting with `…` like a bottom label. A
    // left title ending exactly on the shared junction gets its
    // touching space promoted to a fill below, so one fill stays
    // (ticket 1547).
    let right_at = starts[shared + 1];
    let right_cap = line.len().saturating_sub(1);
    let left_fill = fills[0];
    let (shift, left_mark) = overlay_label(
        &mut line,
        starts[0],
        right_at.saturating_sub(1).max(starts[0]),
        left_title,
        left_fill,
        ascii,
    );
    promote_one_touching_fill(
        &mut line,
        right_at.saturating_sub(1),
        shift,
        mids[shared],
        fills[shared],
    );
    let at = starts[shared + 1].saturating_add_signed(shift);
    let cap = right_cap.saturating_add_signed(shift);
    let right_fill = fills[shared + 1];
    let (_, right_mark) = overlay_label(&mut line, at, cap.max(at), right_title, right_fill, ascii);
    let mut marks = Vec::new();
    marks.extend(left_mark);
    marks.extend(right_mark);
    (line.iter().collect(), marks)
}

/// The pair underline below the pair header: each side thin or
/// heavy on its own (`├───┴───┼───┴──┤`, `+---+---+---+` in
/// ASCII). A mixed seam falls back to the thin `┼` (the one focus
/// rule stays readable); the shared junction is `┷` when both
/// sides are heavy, else `┼` (`+` in ASCII). Within a side the
/// columns close with `┴` when thin and `┷` when heavy, the way
/// the single underline does. The fills follow each side.
pub fn pair_underline(
    left: &[usize],
    right: &[usize],
    left_heavy: bool,
    right_heavy: bool,
    ascii: bool,
) -> String {
    let (widths, shared) = joined_widths(left, right);
    let (left_edge, right_edge) = if ascii {
        ('+', '+')
    } else {
        (
            if left_heavy { '┝' } else { '├' },
            if right_heavy { '┥' } else { '┤' },
        )
    };
    let mut mids = Vec::with_capacity(widths.len().max(1));
    for i in 0..widths.len().max(1) {
        let heavy = if i < left.len() {
            left_heavy
        } else {
            right_heavy
        };
        mids.push(if i == shared {
            if ascii {
                '+'
            } else if left_heavy && right_heavy {
                '┷'
            } else {
                '┼'
            }
        } else if ascii {
            '+'
        } else if heavy {
            '┷'
        } else {
            '┴'
        });
    }
    let mut fills = Vec::with_capacity(widths.len());
    for i in 0..widths.len() {
        let heavy = if i < left.len() {
            left_heavy
        } else {
            right_heavy
        };
        fills.push(if ascii {
            if heavy {
                '='
            } else {
                '-'
            }
        } else if heavy {
            '━'
        } else {
            '─'
        });
    }
    rule_chars(left_edge, &mids, right_edge, &fills, &widths)
        .iter()
        .collect()
}

/// The pair bottom border with a label per leading segment on each
/// side. The border is plain except for the shared junction `┴`
/// (`+`): body rows carry no column rules, so only the labels mark
/// the segments. Labels overlay like [`bottom_border`]. Each side
/// draws its own heaviness; the shared junction is heavy only when
/// both sides are. Returns the line with every label's text range.
#[allow(clippy::too_many_arguments)]
pub fn pair_bottom(
    left_labels: &[&str],
    left: &[usize],
    right_labels: &[&str],
    right: &[usize],
    left_heavy: bool,
    right_heavy: bool,
    ascii: bool,
) -> (String, Vec<(usize, usize)>) {
    assert!(
        left_labels.len() <= left.len(),
        "at most one label per left segment"
    );
    assert!(
        right_labels.len() <= right.len(),
        "at most one label per right segment"
    );
    let (widths, shared) = joined_widths(left, right);
    let (left_edge, right_edge) = if ascii {
        ('+', '+')
    } else {
        (
            if left_heavy { '┗' } else { '└' },
            if right_heavy { '┛' } else { '┘' },
        )
    };
    let side_heavy = |i: usize| {
        if i < left.len() {
            left_heavy
        } else {
            right_heavy
        }
    };
    let mut mids = Vec::with_capacity(widths.len().max(1));
    for i in 0..widths.len().max(1) {
        mids.push(if i == shared {
            if ascii {
                '+'
            } else if left_heavy && right_heavy {
                '┻'
            } else {
                '┴'
            }
        } else if ascii {
            if side_heavy(i) {
                '='
            } else {
                '-'
            }
        } else if side_heavy(i) {
            '━'
        } else {
            '─'
        });
    }
    let fills: Vec<char> = (0..widths.len())
        .map(|i| {
            if ascii {
                if side_heavy(i) {
                    '='
                } else {
                    '-'
                }
            } else if side_heavy(i) {
                '━'
            } else {
                '─'
            }
        })
        .collect();
    let mut line = rule_chars(left_edge, &mids, right_edge, &fills, &widths);
    let starts = segment_starts(&widths);
    let mut marks = Vec::new();
    // Left labels never cross the shared junction; every label caps
    // at the next non-empty label's segment start minus one rule
    // cell, so a long label cuts instead of overwriting its neighbour.
    // Only the shared junction is real here (the rest read plain),
    // and a label ending exactly on it gets its touching space
    // promoted to a fill below, so one fill stays (ticket 1547).
    let mut shift = 0isize;
    for k in 0..left_labels.len() {
        let at = starts[k].saturating_add_signed(shift);
        // The shared junction always caps a left label; a nearer
        // non-empty left label caps it further.
        let mut cap = starts[shared + 1]
            .saturating_add_signed(shift)
            .saturating_sub(1);
        for j in (k + 1)..left_labels.len() {
            if !left_labels[j].is_empty() {
                cap = cap.min(starts[j].saturating_add_signed(shift).saturating_sub(1));
                break;
            }
        }
        let (moved, mark) =
            overlay_label(&mut line, at, cap.max(at), left_labels[k], fills[k], ascii);
        shift += moved;
        marks.extend(mark);
    }
    // The right labels all start at or past the shared segment, so
    // they never move the junction: only the left shift applies.
    let left_shift = shift;
    for k in 0..right_labels.len() {
        let at = starts[shared + 1 + k].saturating_add_signed(shift);
        let mut cap = line.len().saturating_sub(1);
        for j in (k + 1)..right_labels.len() {
            if !right_labels[j].is_empty() {
                cap = starts[shared + 1 + j]
                    .saturating_add_signed(shift)
                    .saturating_sub(1);
                break;
            }
        }
        let (moved, mark) = overlay_label(
            &mut line,
            at,
            cap.max(at),
            right_labels[k],
            fills[shared + 1 + k],
            ascii,
        );
        shift += moved;
        marks.extend(mark);
    }
    // Only the shared junction is real; a label ending exactly on
    // it gets its touching space promoted to a fill, riding the
    // left shift so a double-width label still promotes.
    promote_one_touching_fill(
        &mut line,
        starts[shared + 1].saturating_sub(1),
        left_shift,
        mids[shared],
        fills[shared],
    );
    (line.iter().collect(), marks)
}

/// Join two rendered `│`-edged content rows (header or body) into
/// one pair row sharing a single junction column: the left row
/// keeps its right edge, the right row drops its left edge.
pub fn pair_row(left: &str, right: &str) -> String {
    if left.is_empty() {
        return right.to_string();
    }
    if right.is_empty() {
        return left.to_string();
    }
    let mut out = left.to_string();
    let mut chars = right.chars();
    chars.next();
    out.extend(chars);
    out
}

/// The `--ascii` mirror for every non-ASCII character the ledger
/// tables print: the box set (`─━│┌┐└┘├┤┬┴┼┝┥┷`), the status glyphs
/// (`●◐✕○‖◆✓▲`), the meter blocks (`█░╎`), the ellipsis (`…`) and
/// the empty-age dot (`·`). Box corners, junctions and edges all
/// mirror to `+`; thin runs to `-` and heavy runs to `=`. Unknown
/// characters pass through untouched when ASCII already, else map
/// to `?` so the output stays pure ASCII by construction.
pub const ASCII_TABLE: &[(char, char)] = &[
    ('─', '-'),
    ('━', '='),
    ('│', '|'),
    ('┌', '+'),
    ('┐', '+'),
    ('└', '+'),
    ('┘', '+'),
    ('├', '+'),
    ('┤', '+'),
    ('┬', '+'),
    ('┴', '+'),
    ('┼', '+'),
    ('┝', '+'),
    ('┥', '+'),
    ('┷', '+'),
    ('●', '*'),
    ('◐', 'o'),
    ('✕', 'x'),
    ('○', '-'),
    ('‖', '='),
    ('◆', '!'),
    ('✓', 'v'),
    ('▲', '^'),
    ('█', '#'),
    ('░', '-'),
    ('╎', ':'),
    ('…', '~'),
    ('·', '-'),
];

/// Mirror one character to its ASCII form (see [`ASCII_TABLE`]).
pub fn ascii_of(c: char) -> char {
    if c.is_ascii() {
        return c;
    }
    ASCII_TABLE
        .iter()
        .find(|(from, _)| *from == c)
        .map(|(_, to)| *to)
        .unwrap_or('?')
}

/// Mirror a whole line to ASCII (see [`ASCII_TABLE`]).
pub fn to_ascii(text: &str) -> String {
    text.chars().map(ascii_of).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use unicode_width::UnicodeWidthChar;

    /// The Needs-you-shaped columns the sweep tests fit: KIND and
    /// REF drop before TITLE, AGE drops first of all.
    fn needs_cols() -> Vec<Column> {
        vec![
            Column {
                header: "KIND".to_string(),
                size: Size::Min(10),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 2,
            },
            Column {
                header: "REF".to_string(),
                size: Size::Min(8),
                align: Align::Left,
                cut: Cut::Left,
                shrink: 1,
            },
            Column {
                header: "TITLE".to_string(),
                size: Size::Flex { min: 10, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 3,
            },
            Column {
                header: "AGE".to_string(),
                size: Size::Min(4),
                align: Align::Right,
                cut: Cut::Right,
                shrink: 0,
            },
        ]
    }

    fn aligns(cols: &[Column]) -> Vec<Align> {
        cols.iter().map(|c| c.align).collect()
    }

    fn cuts(cols: &[Column]) -> Vec<Cut> {
        cols.iter().map(|c| c.cut).collect()
    }

    /// Every line the builders emit for one table at one width.
    /// Callers mirror cell text through [`to_ascii`] under
    /// `--ascii` (the way `glyphs::cell` picks its mirror), so the
    /// sweep does the same before rendering.
    fn table_lines(cols: &[Column], outer: usize, ascii: bool, title: &str) -> Vec<String> {
        let widths = fit_columns(cols, outer);
        let head: Vec<&str> = cols.iter().map(|c| c.header.as_str()).collect();
        let unicode = ["◆ Decision", "repo-a#38", "Choose a cache layout", "3m"];
        let mirrored: Vec<String> = unicode.iter().map(|c| to_ascii(c)).collect();
        let cells: Vec<&str> = if ascii {
            mirrored.iter().map(|s| s.as_str()).collect()
        } else {
            unicode.to_vec()
        };
        let lines = vec![
            top_border(title, &widths, false, ascii).0,
            header_row(&head, &widths, &aligns(cols), ascii),
            underline(&widths, false, ascii),
            body_row(&cells, &widths, &aligns(cols), &cuts(cols), ascii),
            bottom_border(&["1 more"], &widths, false, ascii).0,
        ];
        lines
    }

    /// The character index where a substring starts, so label
    /// overlap checks can look at the rule cell before it without
    /// tripping on multibyte junctions.
    fn char_find(line: &str, needle: &str) -> Option<usize> {
        line.find(needle).map(|byte| line[..byte].chars().count())
    }

    /// The character at a character index.
    fn char_at(line: &str, index: usize) -> char {
        line.chars()
            .nth(index)
            .unwrap_or_else(|| panic!("index {index} past {line:?}"))
    }

    /// The character shown at a display column, if a character
    /// starts there: the drift detector the alignment tests share.
    /// Seams never land mid-character, so `None` is a failure.
    fn at_col(line: &str, col: usize) -> char {
        let mut at = 0usize;
        for ch in line.chars() {
            assert!(at <= col, "column {col} lands mid-character in {line:?}");
            if at == col {
                return ch;
            }
            at += UnicodeWidthChar::width(ch).unwrap_or(0);
        }
        panic!("column {col} past the end of {line:?}");
    }

    /// The seam columns a fitted table draws: both edges plus one
    /// per column boundary. Headers carry the edge character
    /// there, bodies a space.
    fn seams(widths: &[usize]) -> Vec<usize> {
        let mut out = vec![0usize];
        let mut at = 0usize;
        for w in widths {
            at += w + 3;
            out.push(at);
        }
        out
    }

    fn assert_seams(header: &str, body: &str, widths: &[usize], outer: usize, ascii: bool) {
        let edge = if ascii { '|' } else { '│' };
        for s in seams(widths) {
            assert_eq!(at_col(header, s), edge, "header seam {s} in {header:?}");
            let want = if s == 0 || s == outer - 1 { edge } else { ' ' };
            assert_eq!(at_col(body, s), want, "body seam {s} in {body:?}");
        }
    }

    #[test]
    fn width_counts_columns_not_characters() {
        assert_eq!(display_width("ab"), 2);
        assert_eq!(display_width("日本語ab"), 8);
        // The ambiguous-width status glyph counts one column, the
        // way the terminal shows it outside a CJK locale: padding
        // past it must add one space, not two.
        assert_eq!(display_width("●"), 1);
        assert_eq!(display_width("◆▲"), 2);
        // A combining mark rides its base: no column of its own.
        assert_eq!(display_width("e\u{301}"), 1);
        // Stacked marks on one base hold no columns together.
        assert_eq!(display_width("a\u{301}\u{327}b"), 2);
    }

    #[test]
    fn pad_to_pads_by_display_width() {
        assert_eq!(pad_to("ab", 4), "ab  ");
        assert_eq!(pad_to("日本", 6), "日本  ");
        assert_eq!(pad_to("●", 3), "●  ");
        assert_eq!(pad_to("e\u{301}x", 4), "e\u{301}x  ");
        // Stacked marks ride the same base: padding counts the base once.
        assert_eq!(pad_to("a\u{301}\u{327}b", 4), "a\u{301}\u{327}b  ");
        // Never cuts.
        assert_eq!(pad_to("abcdef", 4), "abcdef");
    }

    #[test]
    fn truncate_right_keeps_the_start() {
        assert_eq!(
            truncate("Choose a cache layout", 10, Cut::Right, false).as_str(),
            "Choose a …"
        );
        assert_eq!(
            truncate("Choose a cache layout", 10, Cut::Right, true).as_str(),
            "Choose a ~"
        );
        // A wide character that would overflow the last column
        // drops whole: at 4 only `日` fits beside the mark.
        assert_eq!(truncate("日本語", 4, Cut::Right, false).as_str(), "日…");
        assert_eq!(truncate("日本語", 5, Cut::Right, false).as_str(), "日本…");
        // Fits: untouched.
        assert_eq!(truncate("ab", 4, Cut::Right, false).as_str(), "ab");
        assert_eq!(truncate("", 0, Cut::Right, false).as_str(), "");
        assert_eq!(truncate("abc", 1, Cut::Right, false).as_str(), "…");
        assert_eq!(truncate("abc", 1, Cut::Right, true).as_str(), "~");
    }

    #[test]
    fn truncate_cuts_on_grapheme_cluster_boundaries() {
        // Ticket 1422: a tight cut once split a flag pair (`ab🇺…`,
        // `…🇸🇯🇵`), orphaned a joiner (`👨‍…`) or dropped a variation
        // selector's base bare. Every cut below lands on an extended
        // grapheme cluster boundary: one sample per cluster class,
        // every width from 1 to the string's own width, both cuts,
        // both markers.
        let samples = [
            "ab\u{1F1FA}\u{1F1F8}cd",
            "\u{1F468}\u{200D}\u{1F469}\u{200D}\u{1F467} family",
            "\u{1F44B}\u{1F3FD} hi",
            "a\u{26A0}\u{FE0F}b",
            "ae\u{301}b",
            "a\u{301}\u{327}b",
        ];
        for sample in samples {
            let clusters: Vec<&str> = sample.graphemes(true).collect();
            assert!(
                clusters.len() < sample.chars().count(),
                "{sample:?} needs a multi-character cluster to cut through"
            );
            let width = display_width(sample);
            for ascii in [false, true] {
                let mark = if ascii { '~' } else { '…' };
                for max in 1..=width {
                    for cut in [Cut::Right, Cut::Left] {
                        let kept = truncate(sample, max, cut, ascii);
                        if width <= max {
                            assert_eq!(kept.as_str(), sample, "a fit is untouched");
                            continue;
                        }
                        // Whole clusters only: the kept content is a
                        // prefix (Right) or a suffix (Left) ending on
                        // a cluster boundary, never mid-cluster.
                        let (content, kept_count) = match cut {
                            Cut::Right => {
                                assert!(kept.ends_with(mark), "{sample:?} max {max}");
                                let content = kept.strip_suffix(mark).unwrap();
                                let mut prefix = String::new();
                                let mut count = 0usize;
                                for cluster in &clusters {
                                    if prefix.as_str() == content {
                                        break;
                                    }
                                    prefix.push_str(cluster);
                                    count += 1;
                                }
                                assert_eq!(
                                    prefix.as_str(),
                                    content,
                                    "{sample:?} max {max} {cut:?} splits {kept:?}"
                                );
                                (content, count)
                            }
                            Cut::Left => {
                                assert!(kept.starts_with(mark), "{sample:?} max {max}");
                                let content = kept.strip_prefix(mark).unwrap();
                                let mut suffix = String::new();
                                let mut count = 0usize;
                                for cluster in clusters.iter().rev() {
                                    if suffix.as_str() == content {
                                        break;
                                    }
                                    let mut next = String::from(*cluster);
                                    next.push_str(&suffix);
                                    suffix = next;
                                    count += 1;
                                }
                                assert_eq!(
                                    suffix.as_str(),
                                    content,
                                    "{sample:?} max {max} {cut:?} splits {kept:?}"
                                );
                                (content, count)
                            }
                        };
                        // The width stays exact: the cut fills its
                        // budget, and only a whole cluster that cannot
                        // fit leaves a gap short of it.
                        assert!(
                            display_width(kept.as_str()) <= max,
                            "{sample:?} max {max} overflows {kept:?}"
                        );
                        let next = match cut {
                            Cut::Right => clusters.get(kept_count),
                            Cut::Left => clusters
                                .len()
                                .checked_sub(kept_count + 1)
                                .and_then(|i| clusters.get(i)),
                        };
                        if let Some(next) = next {
                            assert!(
                                display_width(content) + display_width(next) > max - 1,
                                "{sample:?} max {max} drops fittable {next:?} in {kept:?}"
                            );
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn truncate_left_keeps_the_end_of_a_ref() {
        assert_eq!(
            truncate("very-long-repo-name#35", 8, Cut::Left, false).as_str(),
            "…name#35"
        );
        assert_eq!(
            truncate("very-long-repo-name#35", 8, Cut::Left, true).as_str(),
            "~name#35"
        );
        // The ticket case: the number survives the cut.
        let kept = truncate("repo-a#tasks#35", 9, Cut::Left, false);
        assert_eq!(kept.as_str(), "…tasks#35");
        assert_eq!(display_width(kept.as_str()), 9);
    }

    #[test]
    fn truncate_never_emits_a_control_byte() {
        assert_eq!(truncate("a\tb\nc", 10, Cut::Right, false).as_str(), "abc");
        assert_eq!(truncate("a\tb\nc", 2, Cut::Left, false).as_str(), "…c");
    }

    #[test]
    fn fit_columns_spreads_surplus_by_flex_weight() {
        let cols = vec![
            Column {
                header: "A".to_string(),
                size: Size::Fixed(6),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 1,
            },
            Column {
                header: "B".to_string(),
                size: Size::Flex { min: 4, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 2,
            },
            Column {
                header: "C".to_string(),
                size: Size::Flex { min: 4, weight: 3 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 3,
            },
        ];
        // Overhead 10, content 30, minimums 14, surplus 16: B takes
        // a quarter (4), C three quarters (12).
        let widths = fit_columns(&cols, 40);
        assert_eq!(widths, vec![6, 8, 16]);
        assert_eq!(widths.iter().sum::<usize>() + 10, 40);
    }

    #[test]
    fn fit_columns_drops_lowest_shrink_first() {
        let cols = needs_cols();
        // At 40 the content (27) is 5 short of the minimums (32):
        // AGE (shrink 0) drops first, then REF (shrink 1).
        let widths = fit_columns(&cols, 40);
        assert_eq!(widths, vec![10, 6, 10, 1]);
        assert_eq!(widths.iter().sum::<usize>() + 13, 40);
        // Narrower still: AGE floors at one, REF keeps dropping
        // before KIND or TITLE move.
        let tighter = fit_columns(&cols, 38);
        assert_eq!(tighter[3], 1);
        assert!(tighter[1] < widths[1]);
        assert_eq!(tighter[0], 10);
        assert_eq!(tighter[2], 10);
    }

    #[test]
    fn fit_columns_empty_fits_nothing() {
        assert!(fit_columns(&[], 80).is_empty());
    }

    #[test]
    fn rules_fill_the_width_with_the_right_junctions() {
        for ascii in [false, true] {
            let widths = vec![12, 8, 20, 5];
            let outer = 12 + 8 + 20 + 5 + 13;
            let top = top_border("Needs you (7)", &widths, false, ascii).0;
            let head = header_row(
                &["KIND", "REF", "TITLE", "AGE"],
                &widths,
                &[Align::Left, Align::Left, Align::Left, Align::Right],
                ascii,
            );
            let thin = underline(&widths, false, ascii);
            let heavy = underline(&widths, true, ascii);
            let bottom = bottom_border(&["1 more"], &widths, false, ascii).0;
            for line in [&top, &head, &thin, &heavy, &bottom] {
                assert_eq!(display_width(line), outer, "{line:?}");
            }
            if ascii {
                for line in [&top, &head, &thin, &heavy, &bottom] {
                    assert!(line.is_ascii(), "{line:?}");
                }
                assert!(top.starts_with("+-"), "{top:?}");
                assert!(heavy.contains("=="), "{heavy:?}");
                assert!(!thin.contains('='), "{thin:?}");
            } else {
                // Ticket 1547 keeps one fill before the first junction,
                // so a long count truncates with `…` instead of touching
                // it: the title still opens the border and a junction
                // still survives.
                assert!(top.starts_with("┌─ Needs you"), "{top:?}");
                assert!(top.contains('┬') && top.ends_with('┐'), "{top:?}");
                assert!(heavy.starts_with('┝') && heavy.ends_with('┥'), "{heavy:?}");
                assert!(heavy.contains('┷') && heavy.contains('━'), "{heavy:?}");
                assert!(!heavy.contains('─'), "{heavy:?}");
                // Body rows carry no column rules, so the thin
                // underline closes the columns and the bottom border
                // runs plain.
                assert!(thin.contains('┴') && !thin.contains('┼'), "{thin:?}");
                assert!(
                    !bottom.contains(['┴', '┼', '┬']),
                    "plain border, got {bottom:?}"
                );
                assert!(bottom.starts_with("└─ 1 more "), "{bottom:?}");
            }
        }
    }

    #[test]
    fn attached_top_shares_the_row_with_detached_junctions() {
        for ascii in [false, true] {
            let widths = vec![76];
            let outer = 80;
            let open = top_border("Peek: repo-a#41 worker", &widths, false, ascii).0;
            let attached = top_border_attached("Peek: repo-a#41 worker", &widths, false, ascii).0;
            assert_eq!(display_width(&attached), outer, "{attached:?}");
            assert_eq!(
                display_width(&attached),
                display_width(&open),
                "attached and detached fill the same frame"
            );
            if ascii {
                assert!(attached.is_ascii(), "{attached:?}");
                assert!(
                    attached.starts_with("+- Peek") && attached.ends_with('+'),
                    "{attached:?}"
                );
            } else {
                assert!(
                    attached.starts_with("├─ Peek: repo-a#41 worker "),
                    "{attached:?}"
                );
                assert!(attached.ends_with('┤'), "{attached:?}");
                assert!(!attached.contains('┌'), "{attached:?}");
            }
        }
    }

    #[test]
    fn the_joining_row_carries_the_shared_junction() {
        // Peek opens attached under the pair, sharing its bottom
        // row: the pair's split column reads `┴` (`+`) on the
        // joining row, closing the pair above, in both glyph sets.
        for ascii in [false, true] {
            let outer = 120;
            let widths = vec![outer - 4];
            let top =
                top_border_attached("Peek: repo-a#41 worker (following)", &widths, false, ascii).0;
            assert_eq!(display_width(&top), outer, "{top:?}");
            let joined = stamp_junction(&top, 65, false, ascii);
            assert_eq!(display_width(&joined), outer, "{joined:?}");
            let mark = if ascii { '+' } else { '┴' };
            assert_eq!(
                char_at_column(&joined, 65),
                mark,
                "the split column closes the pair, got {joined:?}"
            );
            // Title text wins over the rule: a title reaching the
            // split keeps its character, never a stamped junction.
            let long = format!("Peek: {}", "w".repeat(100));
            let stamped = stamp_junction(
                &top_border_attached(&long, &widths, false, ascii).0,
                65,
                false,
                ascii,
            );
            assert_eq!(display_width(&stamped), outer, "{stamped:?}");
            assert_eq!(
                char_at_column(&stamped, 65),
                'w',
                "text survives the stamp, got {stamped:?}"
            );
        }
    }

    fn char_at_column(line: &str, column: usize) -> char {
        let mut taken = 0usize;
        for ch in line.chars() {
            if taken == column {
                return ch;
            }
            taken += unicode_width::UnicodeWidthChar::width(ch).unwrap_or(0);
        }
        ' '
    }

    #[test]
    fn body_cells_line_up_under_the_header() {
        for ascii in [false, true] {
            let cols = needs_cols();
            let outer = 80;
            let widths = fit_columns(&cols, outer);
            let head: Vec<&str> = cols.iter().map(|c| c.header.as_str()).collect();
            let header = header_row(&head, &widths, &aligns(&cols), ascii);
            let body = body_row(
                &["◆ Decision", "repo-a#38", "Choose a cache layout", "3m"],
                &widths,
                &aligns(&cols),
                &cuts(&cols),
                ascii,
            );
            assert_seams(&header, &body, &widths, outer, ascii);
            assert_eq!(display_width(&header), outer);
            assert_eq!(display_width(&body), outer);
        }
    }

    #[test]
    fn wide_combining_and_glyph_cells_show_no_drift() {
        // One cell per class the terminal shows: wide CJK, a
        // combining mark, and every glyph in the ticket set.
        let cols = needs_cols();
        let outer = 80;
        let widths = fit_columns(&cols, outer);
        let head: Vec<&str> = cols.iter().map(|c| c.header.as_str()).collect();
        for cells in [
            ["日本語", "repo-a#38", "Choose a cache layout", "3m"],
            ["e\u{301}xtra", "repo-a#38", "Title", "3m"],
            ["●◆▲✕‖○✓█░╎", "repo-a#38", "Title", "3m"],
        ] {
            let body = body_row(&cells, &widths, &aligns(&cols), &cuts(&cols), false);
            assert_eq!(display_width(body.as_str()), outer, "{body:?}");
            let header = header_row(&head, &widths, &aligns(&cols), false);
            assert_seams(&header, &body, &widths, outer, false);
        }
    }

    #[test]
    fn widths_40_to_200_fill_exactly_with_no_ragged_edge() {
        for outer in 40..=200usize {
            for ascii in [false, true] {
                for line in table_lines(&needs_cols(), outer, ascii, "Needs you (7)") {
                    assert_eq!(
                        display_width(line.as_str()),
                        outer,
                        "width {outer} ascii {ascii}"
                    );
                    assert!(
                        line.chars().all(|c| !c.is_control()),
                        "width {outer} ascii {ascii}: {line:?}"
                    );
                    if ascii {
                        assert!(line.is_ascii(), "width {outer}: {line:?}");
                    }
                }
            }
        }
    }

    #[test]
    fn zero_rows_still_draw_a_framed_table() {
        let cols = needs_cols();
        let widths = fit_columns(&cols, 80);
        let head: Vec<&str> = cols.iter().map(|c| c.header.as_str()).collect();
        let lines = vec![
            top_border("Needs you (0)", &widths, false, false).0,
            header_row(&head, &widths, &aligns(&cols), false),
            underline(&widths, false, false),
            bottom_border(&[], &widths, false, false).0,
        ];
        assert_eq!(lines.len(), 4);
        for line in &lines {
            assert_eq!(display_width(line), 80, "{line:?}");
        }
    }

    #[test]
    fn a_title_longer_than_the_border_cuts_with_a_mark() {
        let widths = vec![6, 6];
        let outer = 6 + 6 + 7;
        let (top, _) = top_border(
            "A very long pane title that cannot fit",
            &widths,
            false,
            false,
        );
        assert_eq!(display_width(top.as_str()), outer, "{top:?}");
        assert!(top.contains('…'), "{top:?}");
        assert!(!top.contains("cannot fit"), "{top:?}");
        let (ascii, _) = top_border(
            "A very long pane title that cannot fit",
            &widths,
            false,
            true,
        );
        assert!(ascii.is_ascii(), "{ascii:?}");
        assert!(ascii.contains('~'), "{ascii:?}");
    }

    #[test]
    fn a_long_title_keeps_one_fill_before_every_junction() {
        // Ticket 1547: `┌─ Needs you (39) ┬` once touched the
        // junction. An exact-fit title gets its touching space
        // promoted to a fill instead, in both glyph sets, and the
        // pair titles keep their dash before the shared junction
        // too.
        for ascii in [false, true] {
            // An exact fit: `─ Needs you (39) ` is 17 columns, and the
            // first segment holds exactly 17, so the title used to
            // touch the junction (`┌─ Needs you (39) ┬`). The touch
            // becomes a fill instead, and the full count still reads.
            let widths = vec![15, 10];
            let top = top_border("Needs you (39)", &widths, false, ascii).0;
            let fill = if ascii { '-' } else { '─' };
            assert!(
                top.contains("Needs you (39)"),
                "the full count still reads, got {top:?}"
            );
            let chars: Vec<char> = top.chars().collect();
            assert_eq!(
                chars[1 + 17 - 1],
                fill,
                "one fill before the junction, got {top:?}"
            );
            if !ascii {
                assert_eq!(chars[1 + 17], '┬', "the junction survives, got {top:?}");
            }
            assert_eq!(display_width(top.as_str()), 15 + 10 + 7, "{top:?}");
            let pair = pair_top(
                "Needs you (39)",
                &[10],
                "Limits",
                &[10],
                false,
                false,
                false,
                ascii,
            )
            .0;
            let chars: Vec<char> = pair.chars().collect();
            assert_eq!(
                chars[1 + 12 - 1],
                fill,
                "one fill before the shared junction, got {pair:?}"
            );
            // The pair bottom keeps the same dash on its one real
            // junction: a left label ending exactly on the shared
            // junction gets its touching space promoted to a fill.
            // (Single bottom borders read plain by design, so only
            // the shared pair junction applies.)
            let bottom = pair_bottom(&["123456789"], &[10], &["R"], &[10], false, false, ascii).0;
            let chars: Vec<char> = bottom.chars().collect();
            assert_eq!(
                chars[1 + 12 - 1],
                fill,
                "one fill before the shared junction, got {bottom:?}"
            );
            if !ascii {
                assert_eq!(chars[1 + 12], '┴', "the junction survives, got {bottom:?}");
            }
            assert_eq!(display_width(bottom.as_str()), 27, "{bottom:?}");
        }
    }

    #[test]
    fn a_wide_title_keeps_one_fill_before_every_junction() {
        // A double-width title shifts the characters behind it, so
        // the shift-blind promotion once skipped it and the title
        // touched the junction. The promotion rides the overlay's
        // own character-count change, so a zero-width-joiner family
        // ending exactly on a junction still keeps its fill. Unicode
        // only: the ASCII path only ever sees mirrored text.
        let family = "👨\u{200D}👩\u{200D}👧";
        assert_eq!(display_width(family), 2, "setup: the family is two columns");
        // `─ ` + family + 12 letters + ` ` spans 17 columns, ending
        // exactly on the junction past a 15-wide first segment, so
        // the trailing space promotes to a fill before it.
        let top = top_border(&format!("{family}abcdefghijkl"), &[15, 10], false, false).0;
        assert_eq!(display_width(top.as_str()), 32, "{top:?}");
        assert!(
            top.contains("abcdefghijkl─\u{252c}"),
            "one fill before the junction, got {top:?}"
        );
        // The pair top keeps the same dash before the shared
        // junction: `─ ` + family + 7 letters + ` ` spans 12
        // columns, ending exactly on it past a 10-wide left side.
        let pair = pair_top(
            &format!("{family}abcdefg"),
            &[10],
            "Limits",
            &[10],
            false,
            false,
            false,
            false,
        )
        .0;
        assert_eq!(display_width(pair.as_str()), 27, "{pair:?}");
        assert!(
            pair.contains("abcdefg─\u{252c}"),
            "one fill before the shared junction, got {pair:?}"
        );
        // The pair bottom keeps the same dash on its one real
        // junction for the same label geometry.
        let bottom = pair_bottom(
            &[&format!("{family}abcdefg")],
            &[10],
            &["R"],
            &[10],
            false,
            false,
            false,
        )
        .0;
        assert_eq!(display_width(bottom.as_str()), 27, "{bottom:?}");
        assert!(
            bottom.contains("abcdefg─\u{2534}"),
            "one fill before the shared junction, got {bottom:?}"
        );
    }

    #[test]
    fn emoji_sequences_hold_the_edge() {
        // Per-character sums miscount emoji: ⚠️ is one char-width
        // plus a zero-width selector for two columns whole, while a
        // zero-joiner family is six char-widths for two columns
        // whole. Both once drifted the edge; every width below is
        // whole-string, so both hold it.
        let warnings: String = "⚠️".repeat(16);
        let (top, _) = top_border(warnings.as_str(), &[10, 10], false, false);
        assert_eq!(display_width(top.as_str()), 27, "{top:?}");
        let row = body_row(
            &["⚠️ ⚠️ ⚠️ ⚠️ ⚠️ ⚠️ fix", "REF"],
            &[10, 10],
            &[Align::Left, Align::Left],
            &[Cut::Right, Cut::Right],
            false,
        );
        assert_eq!(display_width(row.as_str()), 27, "{row:?}");
        // A joiner family, a flag pair and a skin-tone sequence all
        // keep or drop whole at width 10, and their titles frame.
        for cell in [
            "👨\u{200D}👩\u{200D}👧 family fixes",
            "🇺🇸 flag flies",
            "👋\u{1F3FD} tone marks",
        ] {
            let kept = truncate(cell, 10, Cut::Right, false);
            assert_eq!(display_width(kept.as_str()), 10, "{cell:?}");
            assert!(kept.ends_with('…'), "{cell:?} {kept:?}");
            let (top, _) = top_border(cell, &[10, 10], false, false);
            assert_eq!(display_width(top.as_str()), 27, "{cell:?}");
        }
        // Cutting from the left keeps the whole emoji too: the
        // joiner family drops or keeps as one grapheme, never half.
        let kept = truncate("xy👨\u{200D}👩\u{200D}👧z", 4, Cut::Left, false);
        assert_eq!(display_width(kept.as_str()), 4, "{kept:?}");
        assert!(kept.starts_with('…'), "{kept:?}");
        assert!(kept.contains("👨\u{200D}👩\u{200D}👧"), "{kept:?}");
    }

    #[test]
    fn bottom_labels_cap_at_the_next_label_and_hold_the_edge() {
        // A long first label once spilled into the next segment and
        // the next label overwrote its tail. Each label now caps at
        // the next non-empty label's start minus one rule cell,
        // cutting with `…`. The border itself runs plain (body rows
        // carry no column rules), so only the labels mark segments.
        for outer in 20..=80usize {
            let cols = needs_cols();
            let widths = fit_columns(&cols, outer);
            // Under `--ascii` the caller mirrors text first (the way
            // `table_lines` mirrors cells through `to_ascii`), so the
            // builders only ever see ASCII.
            let mirrored: Vec<String> = ["○ 1 ended, za to unfold", "1 more"]
                .iter()
                .map(|s| to_ascii(s))
                .collect();
            for ascii in [false, true] {
                let shown: Vec<&str> = if ascii {
                    mirrored.iter().map(|s| s.as_str()).collect()
                } else {
                    vec!["○ 1 ended, za to unfold", "1 more"]
                };
                let (bottom, _) = bottom_border(&shown, &widths, false, ascii);
                assert_eq!(display_width(bottom.as_str()), outer, "outer {outer}");
                assert!(
                    bottom.chars().all(|c| !c.is_control()),
                    "outer {outer}: {bottom:?}"
                );
                // No mid junctions: the two labels share one plain
                // run, cut apart by the capping rule.
                if ascii {
                    assert!(bottom.is_ascii(), "outer {outer}: {bottom:?}");
                    assert_eq!(
                        bottom.chars().filter(|&c| c == '+').count(),
                        2,
                        "only the edges stay '+', got {bottom:?} outer {outer}"
                    );
                } else {
                    assert!(
                        !bottom.contains(['┴', '┼', '┬']),
                        "plain border, got {bottom:?} outer {outer}"
                    );
                }
            }
        }
        // At a comfortable width both labels read whole-ish: the
        // first cuts, the second survives untouched.
        let widths = fit_columns(&needs_cols(), 60);
        let (bottom, _) = bottom_border(
            &["○ 1 ended, za to unfold", "1 more"],
            &widths,
            false,
            false,
        );
        assert!(bottom.contains('…'), "{bottom:?}");
        assert!(bottom.contains("1 more"), "{bottom:?}");
        assert!(
            !bottom.contains(['┴', '┼', '┬']),
            "plain border, got {bottom:?}"
        );
    }

    #[test]
    fn pair_bottom_labels_keep_the_shared_junction() {
        // The pair version of the overwrite above: the left label
        // never crosses the shared junction, so the `┴` survives
        // and the right label reads.
        let left_cols = vec![
            Column {
                header: "STATUS".to_string(),
                size: Size::Min(10),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 2,
            },
            Column {
                header: "REF".to_string(),
                size: Size::Min(8),
                align: Align::Left,
                cut: Cut::Left,
                shrink: 1,
            },
        ];
        let right_cols = vec![
            Column {
                header: "NAME".to_string(),
                size: Size::Flex { min: 10, weight: 1 },
                align: Align::Left,
                cut: Cut::Right,
                shrink: 3,
            },
            Column {
                header: "READING".to_string(),
                size: Size::Min(6),
                align: Align::Left,
                cut: Cut::Right,
                shrink: 0,
            },
        ];
        for outer in 30..=80usize {
            let left_outer = (outer + 1) / 2;
            let right_outer = outer - left_outer + 1;
            if left_outer < 9 || right_outer < 9 {
                continue;
            }
            let left = fit_columns(&left_cols, left_outer);
            let right = fit_columns(&right_cols, right_outer);
            let pair_outer = left_outer + right_outer - 1;
            let mirror_left = to_ascii("○ 1 ended, za to unfold");
            for ascii in [false, true] {
                let shown_left = if ascii {
                    mirror_left.as_str()
                } else {
                    "○ 1 ended, za to unfold"
                };
                let (bottom, _) = pair_bottom(
                    &[shown_left],
                    &left,
                    &["1 more"],
                    &right,
                    false,
                    false,
                    ascii,
                );
                assert_eq!(display_width(bottom.as_str()), pair_outer, "outer {outer}");
                assert!(
                    bottom.chars().all(|c| !c.is_control()),
                    "outer {outer}: {bottom:?}"
                );
                // The shared junction always survives: left labels cap
                // there, and the right label's splice starts past it.
                if let Some(pos) = char_find(bottom.as_str(), "1 more") {
                    let mark = if ascii { '+' } else { '┴' };
                    assert_eq!(
                        char_at(bottom.as_str(), pos - 3),
                        mark,
                        "outer {outer}: {bottom:?}"
                    );
                }
                if ascii {
                    assert!(bottom.is_ascii(), "outer {outer}: {bottom:?}");
                }
            }
        }
        let left = vec![10, 8];
        let right = vec![14, 6];
        let (bottom, _) = pair_bottom(
            &["○ 1 ended, za to unfold"],
            &left,
            &["1 more"],
            &right,
            false,
            false,
            false,
        );
        assert!(bottom.contains("1 more"), "{bottom:?}");
        assert!(bottom.contains('┴'), "{bottom:?}");
        assert!(bottom.contains('…'), "{bottom:?}");
    }

    #[test]
    fn empty_column_lists_draw_bare_edges() {
        assert_eq!(top_border("Title", &[], false, false).0.as_str(), "┌┐");
        assert_eq!(top_border("Title", &[], false, true).0.as_str(), "++");
        assert_eq!(underline(&[], false, false).as_str(), "├┤");
        assert_eq!(underline(&[], true, false).as_str(), "┝┥");
        assert_eq!(underline(&[], true, true).as_str(), "++");
        assert_eq!(underline(&[], false, true).as_str(), "++");
        assert_eq!(bottom_border(&[], &[], false, false).0.as_str(), "└┘");
        assert_eq!(bottom_border(&[], &[], true, false).0.as_str(), "┗┛");
        assert_eq!(bottom_border(&[], &[], false, true).0.as_str(), "++");
        assert_eq!(header_row(&[], &[], &[], false).as_str(), "││");
        assert_eq!(header_row(&[], &[], &[], true).as_str(), "||");
        assert_eq!(body_row(&[], &[], &[], &[], false).as_str(), "││");
        assert_eq!(body_row(&[], &[], &[], &[], true).as_str(), "||");
    }

    #[test]
    fn wide_and_combining_titles_hold_the_edge() {
        // The reported panic: a CJK title once spliced display
        // columns by char index. Every title below must draw
        // without panicking and keep the outer width.
        for title in ["日本語のタイトル", "e\u{301}xtra title", "●◆▲ mixed title"] {
            for ascii in [false, true] {
                // Under `--ascii` the caller mirrors text first (the
                // way `table_lines` mirrors cells through `to_ascii`),
                // so the builders only ever see ASCII.
                let mirrored = to_ascii(title);
                let shown = if ascii { mirrored.as_str() } else { title };
                let widths = vec![6, 6];
                let outer = 6 + 6 + 7;
                let (top, _) = top_border(shown, &widths, false, ascii);
                assert_eq!(display_width(top.as_str()), outer, "{title:?}");
                assert!(top.chars().all(|c| !c.is_control()), "{title:?}");
                let (bottom, _) = bottom_border(&[shown], &widths, false, ascii);
                assert_eq!(display_width(bottom.as_str()), outer, "{title:?}");
                if ascii {
                    assert!(top.is_ascii(), "{title:?} {top:?}");
                    assert!(bottom.is_ascii(), "{title:?} {bottom:?}");
                }
            }
        }
    }

    #[test]
    fn spilling_wide_labels_keep_each_later_segment_on_the_edge() {
        // The first label spills across the junction into the
        // second segment; the second splice must not cut a wide
        // character in half or move the right edge.
        for ascii in [false, true] {
            let widths = vec![4, 10];
            let outer = 4 + 10 + 7;
            let left = "日本語のタイトルです";
            let shown = if ascii {
                to_ascii(left)
            } else {
                left.to_string()
            };
            let (bottom, _) = bottom_border(&[shown.as_str(), "R"], &widths, false, ascii);
            assert_eq!(display_width(bottom.as_str()), outer, "{bottom:?}");
            assert!(bottom.contains('R'), "{bottom:?}");
            let (top, _) = pair_top(
                shown.as_str(),
                &widths,
                "R",
                &widths,
                true,
                false,
                false,
                ascii,
            );
            assert_eq!(display_width(top.as_str()), 4 + 10 + 4 + 10 + 3 * 4 + 1);
            assert!(top.contains('R'), "{top:?}");
        }
    }

    #[test]
    fn truncate_left_keeps_marks_with_their_base_and_drops_wide_whole() {
        // The acute rides `b`, never the cut marker.
        assert_eq!(truncate("ab\u{301}c", 2, Cut::Left, false).as_str(), "…c");
        assert_eq!(
            truncate("xab\u{301}c", 3, Cut::Left, false).as_str(),
            "…b\u{301}c"
        );
        // A wide character that would overflow the last column
        // drops whole, like [`Cut::Right`] does.
        assert_eq!(truncate("日本ab", 4, Cut::Left, false).as_str(), "…ab");
        let kept = truncate("日本ab", 5, Cut::Left, false);
        assert_eq!(kept.as_str(), "…本ab");
        assert_eq!(display_width(kept.as_str()), 5);
    }

    #[test]
    fn pair_top_detached_opens_the_screen() {
        let left = vec![10, 8];
        let right = vec![14, 6];
        let pair_outer = 10 + 8 + 14 + 6 + 3 * 4 + 1;
        for ascii in [false, true] {
            let (top, _) = pair_top(
                "Running now (4)",
                &left,
                "Limits",
                &right,
                false,
                false,
                false,
                ascii,
            );
            assert_eq!(display_width(top.as_str()), pair_outer, "{top:?}");
            if ascii {
                assert!(top.starts_with("+-"), "{top:?}");
            } else {
                assert!(top.starts_with('┌') && top.ends_with('┐'), "{top:?}");
                assert!(top.contains('┬'), "{top:?}");
            }
        }
    }

    #[test]
    fn pair_underline_both_heavy_shares_a_heavy_junction() {
        let left = vec![10, 8];
        let right = vec![14, 6];
        let rule = pair_underline(&left, &right, true, true, false);
        assert!(rule.starts_with('┝') && rule.ends_with('┥'), "{rule:?}");
        assert!(rule.contains('┷') && rule.contains('━'), "{rule:?}");
        assert!(!rule.contains('─') && !rule.contains('┼'), "{rule:?}");
        let ascii = pair_underline(&left, &right, true, true, true);
        assert!(ascii.contains("=="), "{ascii:?}");
        assert!(!ascii.contains("--"), "{ascii:?}");
    }

    #[test]
    fn ascii_of_unknown_characters_falls_back_to_a_mark() {
        assert_eq!(ascii_of('é'), '?');
        assert_eq!(ascii_of('日'), '?');
        assert_eq!(ascii_of('a'), 'a');
        assert!(ascii_of('?').is_ascii());
    }

    #[test]
    fn pair_builders_share_one_junction_column() {
        let left = vec![10, 8];
        let right = vec![14, 6];
        let pair_outer = 10 + 8 + 14 + 6 + 3 * 4 + 1;
        for ascii in [false, true] {
            let (top, _) = pair_top(
                "Running now (4)",
                &left,
                "Limits",
                &right,
                true,
                false,
                false,
                ascii,
            );
            let head = pair_row(
                &header_row(
                    &["STATUS", "REF"],
                    &left,
                    &[Align::Left, Align::Left],
                    ascii,
                ),
                &header_row(
                    &["NAME", "READING"],
                    &right,
                    &[Align::Left, Align::Left],
                    ascii,
                ),
            );
            let rule = pair_underline(&left, &right, true, false, ascii);
            let body = pair_row(
                &body_row(
                    &["lost", "repo-a#41"],
                    &left,
                    &[Align::Left, Align::Left],
                    &[Cut::Right, Cut::Left],
                    ascii,
                ),
                &body_row(
                    &["provider-a", "Pacing is normal."],
                    &right,
                    &[Align::Left, Align::Left],
                    &[Cut::Right, Cut::Right],
                    ascii,
                ),
            );
            let (bottom, _) = pair_bottom(
                &["1 ended"],
                &left,
                &["1 more"],
                &right,
                false,
                false,
                ascii,
            );
            for line in [&top, &head, &rule, &body, &bottom] {
                assert_eq!(display_width(line), pair_outer, "{line:?}");
                assert!(line.chars().all(|c| !c.is_control()), "{line:?}");
            }
            if ascii {
                for line in [&top, &head, &rule, &body, &bottom] {
                    assert!(line.is_ascii(), "{line:?}");
                }
                assert!(top.starts_with("+-"), "{top:?}");
                // The heavy left fill meets the thin right fill.
                assert!(rule.contains("==") && rule.contains("--"), "{rule:?}");
            } else {
                assert!(top.starts_with("├─ Running now (4) "), "{top:?}");
                assert!(top.contains("─ Limits "), "{top:?}");
                assert!(top.contains('┬'), "{top:?}");
                assert!(rule.starts_with('┝') && rule.ends_with('┤'), "{rule:?}");
                assert!(bottom.contains('┴'), "{bottom:?}");
            }
        }
    }

    #[test]
    fn ascii_map_covers_every_box_and_glyph_character() {
        for (from, to) in ASCII_TABLE {
            assert!(to.is_ascii(), "{from:?} mirrors to ASCII");
            assert_ne!(*from, *to, "{from:?} changes under --ascii");
        }
        // Every character the tables can print mirrors to ASCII.
        let domain: String = ASCII_TABLE.iter().map(|(from, _)| *from).collect();
        assert!(to_ascii(domain.as_str()).is_ascii());
        // The ticket glyph set is all in the map.
        for ch in "●◆▲✕‖○✓█░╎".chars() {
            assert!(
                ASCII_TABLE.iter().any(|(from, _)| *from == ch),
                "{ch:?} mapped"
            );
        }
        // Spot checks against the mockups.
        assert_eq!(ascii_of('┷'), '+');
        assert_eq!(ascii_of('━'), '=');
        assert_eq!(ascii_of('─'), '-');
        assert_eq!(ascii_of('│'), '|');
        assert_eq!(ascii_of('●'), '*');
        assert_eq!(ascii_of('◐'), 'o');
        assert_eq!(ascii_of('✕'), 'x');
        assert_eq!(ascii_of('○'), '-');
        assert_eq!(ascii_of('‖'), '=');
        assert_eq!(ascii_of('◆'), '!');
        assert_eq!(ascii_of('✓'), 'v');
        assert_eq!(ascii_of('▲'), '^');
        assert_eq!(ascii_of('█'), '#');
        assert_eq!(ascii_of('░'), '-');
        assert_eq!(ascii_of('╎'), ':');
        assert_eq!(ascii_of('…'), '~');
        assert_eq!(ascii_of('·'), '-');
        assert_eq!(ascii_of('a'), 'a');
    }

    #[test]
    fn every_line_is_clean_safe() {
        for ascii in [false, true] {
            let cols = needs_cols();
            for line in table_lines(&cols, 80, ascii, "Needs you (7)\t") {
                assert!(line.chars().all(|c| !c.is_control()), "{line:?}");
            }
            let widths = fit_columns(&cols, 80);
            let dirty = body_row(
                &["a\tb", "c\nd", "e\u{1}f", "3m"],
                &widths,
                &aligns(&cols),
                &cuts(&cols),
                ascii,
            );
            assert!(!dirty.chars().any(|c| c.is_control()), "{dirty:?}");
        }
    }

    #[test]
    fn focused_borders_draw_heavy_and_unfocused_thin() {
        // The focused frame is the heavy rule in both glyph sets;
        // the unfocused frames stay thin. A title reaching the
        // junction wins over it (the overlay rule), so the junction
        // asserts on the untitled border.
        for ascii in [false, true] {
            let widths = vec![12, 8];
            let (heavy, _) = top_border("Needs you (7)", &widths, true, ascii);
            let (thin, _) = top_border("Needs you (7)", &widths, false, ascii);
            assert_eq!(display_width(&heavy), display_width(&thin));
            let (bare_heavy, _) = top_border("", &widths, true, ascii);
            let (bare_thin, _) = top_border("", &widths, false, ascii);
            if ascii {
                assert!(heavy.contains("=="), "{heavy:?}");
                assert!(!heavy.contains("--"), "{heavy:?}");
                assert!(thin.contains("--"), "{thin:?}");
            } else {
                assert!(heavy.starts_with("┏━"), "{heavy:?}");
                assert!(heavy.contains('━'), "{heavy:?}");
                assert!(!heavy.contains('─'), "{heavy:?}");
                assert!(bare_heavy.contains('┳'), "{bare_heavy:?}");
                assert!(thin.starts_with("┌─"), "{thin:?}");
                assert!(bare_thin.contains('┬'), "{bare_thin:?}");
            }
            let (heavy_bottom, _) = bottom_border(&["1 more"], &widths, true, ascii);
            let (thin_bottom, _) = bottom_border(&["1 more"], &widths, false, ascii);
            assert_eq!(display_width(&heavy_bottom), display_width(&thin_bottom));
            if ascii {
                assert!(heavy_bottom.contains("=="), "{heavy_bottom:?}");
            } else {
                assert!(heavy_bottom.starts_with("┗━"), "{heavy_bottom:?}");
                assert!(!heavy_bottom.contains('─'), "{heavy_bottom:?}");
                assert!(thin_bottom.starts_with("└─"), "{thin_bottom:?}");
            }
        }
    }

    #[test]
    fn title_and_label_marks_cover_their_text() {
        // The mark is the title's own display-column range: the
        // painter's tone span, never the border fills around it.
        let (top, marks) = top_border("Needs you (7)", &[20], false, false);
        assert_eq!(marks.len(), 1);
        let (start, end) = marks[0];
        // Columns, not chars: the range covers the title text in
        // display columns (the border writes edge, fill, space,
        // title), so slice by walking whole characters.
        assert_eq!((start, end), (3, 3 + display_width("Needs you (7)")));
        let mut at = 0usize;
        let mut kept = String::new();
        for ch in top.chars() {
            let width = unicode_width::UnicodeWidthChar::width(ch).unwrap_or(0);
            if at >= start && at + width <= end {
                kept.push(ch);
            }
            at += width;
        }
        assert_eq!(kept, "Needs you (7)");
        let (bottom, marks) = bottom_border(&["1 more", "2 more"], &[20, 20], false, false);
        assert_eq!(marks.len(), 2);
        // Each mark covers its label's own text: slice the finished
        // line by display columns and read the words back.
        let chars: Vec<char> = bottom.chars().collect();
        let mut cols = vec![0usize; chars.len() + 1];
        for (i, ch) in chars.iter().enumerate() {
            cols[i + 1] = cols[i] + unicode_width::UnicodeWidthChar::width(*ch).unwrap_or(0);
        }
        for ((start, end), label) in marks.into_iter().zip(["1 more", "2 more"]) {
            assert!(end - start == display_width(label), "{label:?}");
            let kept: String = chars
                .iter()
                .enumerate()
                .filter(|(i, _)| cols[*i] >= start && cols[*i + 1] <= end)
                .map(|(_, ch)| ch)
                .collect();
            assert_eq!(kept, label, "{label:?}");
        }
    }

    #[test]
    fn body_row_spans_measure_cells_in_display_columns() {
        use crate::theme::Tone;
        // Two cells with two tones each: the spans cover the fitted
        // cells exactly, in display columns.
        let cells = vec![
            vec![
                CellSeg::plain("✕ ".to_string(), Tone::Err),
                CellSeg::plain("Agent lost".to_string(), Tone::Text),
            ],
            // `repo-a#41` is nine columns: the span covers the text,
            // the padding carries no tone.
            vec![CellSeg::plain("repo-a#41".to_string(), Tone::Text)],
        ];
        let (line, spans) = body_row_spans(
            &cells,
            &[13, 9],
            &[Align::Left, Align::Left],
            &[Cut::Right, Cut::Left],
            false,
        );
        assert_eq!(
            line,
            body_row(
                &["✕ Agent lost", "repo-a#41"],
                &[13, 9],
                &[Align::Left, Align::Left],
                &[Cut::Right, Cut::Left],
                false,
            )
        );
        assert_eq!(
            spans,
            vec![
                ToneSpan::of(2, 4, Tone::Err).unwrap(),
                ToneSpan::of(4, 14, Tone::Text).unwrap(),
                ToneSpan::of(18, 27, Tone::Text).unwrap(),
            ]
        );
        // Truncation clips spans with the text: the cut run keeps
        // its tone and nothing spans the padding.
        let cells = vec![vec![
            CellSeg::plain("queued ".to_string(), Tone::Dim),
            CellSeg::plain("2".to_string(), Tone::Text),
        ]];
        let (line, spans) = body_row_spans(&cells, &[5], &[Align::Left], &[Cut::Right], false);
        assert_eq!(display_width(&line), 5 + 4);
        assert_eq!(
            spans,
            vec![ToneSpan::of(2, 2 + 5, Tone::Dim).unwrap(),],
            "the count is cut, the label keeps its tone, got {line:?}"
        );
    }
}
