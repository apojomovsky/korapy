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

use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};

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
/// whole, and a combining mark rides with its base character (it
/// takes no column of its own). [`Cut::Right`] keeps the start for
/// titles, [`Cut::Left`] keeps the end for refs.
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
    match cut {
        Cut::Right => {
            let mut out = String::new();
            let mut taken = 0usize;
            for ch in text.chars() {
                let w = UnicodeWidthChar::width(ch).unwrap_or(0);
                if w == 0 {
                    out.push(ch);
                    continue;
                }
                if taken + w > max - 1 {
                    break;
                }
                out.push(ch);
                taken += w;
            }
            out.push(mark);
            out
        }
        Cut::Left => {
            let chars: Vec<char> = text.chars().collect();
            let mut kept: Vec<char> = Vec::new();
            // Combining marks wait here until the base they ride
            // keeps: a cut never orphans a mark onto the cut marker.
            let mut pending: Vec<char> = Vec::new();
            let mut taken = 0usize;
            for &ch in chars.iter().rev() {
                let w = UnicodeWidthChar::width(ch).unwrap_or(0);
                if w == 0 {
                    pending.push(ch);
                    continue;
                }
                if taken + w > max - 1 {
                    break;
                }
                kept.append(&mut pending);
                kept.push(ch);
                taken += w;
            }
            let mut out = mark.to_string();
            for ch in kept.iter().rev() {
                out.push(*ch);
            }
            out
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
/// what fits before the right edge. A junction the label reaches
/// is skipped (the label wins); an empty label, or no room for
/// even one character, leaves the dashes alone. The splice counts
/// display columns throughout, so a wide or combining character in
/// the label never panics and never moves the right edge. Returns
/// the change in character count, so callers overlaying several
/// labels left to right can shift the later starts past it.
fn overlay_label(
    line: &mut Vec<char>,
    start: usize,
    label: &str,
    fill: char,
    ascii: bool,
) -> isize {
    if label.is_empty() || start >= line.len() {
        return 0;
    }
    // Display columns from `start` to the right edge: the line may
    // already carry a wide label from an earlier overlay, so the
    // char count is not the width.
    let available: usize = line[start..line.len() - 1]
        .iter()
        .map(|c| UnicodeWidthChar::width(*c).unwrap_or(0))
        .sum();
    let kept = truncate(label, available.saturating_sub(3), Cut::Right, ascii);
    if kept.is_empty() {
        return 0;
    }
    let mut prefix = String::new();
    prefix.push(fill);
    prefix.push(' ');
    prefix.push_str(&kept);
    prefix.push(' ');
    let span = display_width(prefix.as_str()).min(available);
    // Drain up to `span` display columns, keeping a combining mark
    // with its base so no cut orphans one onto the fill. A wide
    // character straddling the span boundary stays put (an earlier
    // wide label can spill into this segment); `taken` then lands
    // short of `span` and the insert below covers exactly what was
    // drained, so the right edge never moves.
    let mut end = start;
    let mut taken = 0usize;
    while end < line.len() && taken < span {
        let w = UnicodeWidthChar::width(line[end]).unwrap_or(0);
        if w == 0 {
            end += 1;
            continue;
        }
        if taken + w > span {
            break;
        }
        end += 1;
        taken += w;
        while end < line.len() && UnicodeWidthChar::width(line[end]).unwrap_or(0) == 0 {
            end += 1;
        }
    }
    let mut piece = String::new();
    let mut used = 0usize;
    let mut pending = String::new();
    let mut rest = prefix.chars();
    loop {
        match rest.next() {
            None => {
                piece.push_str(&pending);
                break;
            }
            Some(ch) => {
                let w = UnicodeWidthChar::width(ch).unwrap_or(0);
                if w == 0 {
                    pending.push(ch);
                    continue;
                }
                if used + w > taken {
                    break;
                }
                piece.push_str(&pending);
                pending.clear();
                piece.push(ch);
                used += w;
            }
        }
    }
    let old_len = line.len();
    let mut insert: Vec<char> = piece.chars().collect();
    insert.extend(std::iter::repeat_n(fill, taken - used));
    line.splice(start..end, insert);
    line.len() as isize - old_len as isize
}

/// The top border with the table title in it
/// (`┌─ Needs you (7) ┬───┐`, `+-- ... --+` in ASCII).
pub fn top_border(title: &str, widths: &[usize], ascii: bool) -> String {
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', '-')
    } else {
        ('┌', '┬', '┐', '─')
    };
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left, &mids, right, &fills, widths);
    let starts = segment_starts(widths);
    if let Some(&start) = starts.first() {
        overlay_label(&mut line, start, title, fill, ascii);
    }
    line.iter().collect()
}

/// Overlay one label per leading segment, shifting each later
/// start past the character-count change the earlier overlays made
/// (a wide label is fewer chars than the columns it covers).
fn overlay_labels(
    line: &mut Vec<char>,
    starts: &[usize],
    labels: &[&str],
    fill: char,
    ascii: bool,
) {
    let mut shift = 0isize;
    for (k, label) in labels.iter().enumerate() {
        let at = starts[k].saturating_add_signed(shift);
        shift += overlay_label(line, at, label, fill, ascii);
    }
}

/// The header row of column names (`│ KIND │ REF │`, `|` in
/// ASCII). Headers cut right on overflow; they are short words by
/// construction.
pub fn header_row(headers: &[&str], widths: &[usize], aligns: &[Align], ascii: bool) -> String {
    assert_eq!(headers.len(), widths.len(), "headers and widths align");
    assert_eq!(headers.len(), aligns.len(), "headers and aligns align");
    let cuts = vec![Cut::Right; headers.len()];
    let cells = fit_cells(headers, widths, aligns, &cuts, ascii);
    let edge = if ascii { '|' } else { '│' };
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

/// The underline below the header: thin (`├─┼─┤`, `+--+` in ASCII)
/// for every unfocused pane, heavy (`┝━┷━┥`, `+==+` in ASCII) for
/// the one focused pane. The heavy underline is the one focus
/// rule, so exactly one table per screen draws it.
pub fn underline(widths: &[usize], heavy: bool, ascii: bool) -> String {
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', if heavy { '=' } else { '-' })
    } else if heavy {
        ('┝', '┷', '┥', '━')
    } else {
        ('├', '┼', '┤', '─')
    };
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
/// words.
pub fn body_row(
    cells: &[&str],
    widths: &[usize],
    aligns: &[Align],
    cuts: &[Cut],
    ascii: bool,
) -> String {
    let fitted = fit_cells(cells, widths, aligns, cuts, ascii);
    let edge = if ascii { '|' } else { '│' };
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

/// The bottom border with a label per leading segment
/// (`└─ ○ 1 ended, za to unfold ─┴─ 1 more ─┘`): label `k` rides
/// in segment `k`, so a two-table pair names each side. Fewer
/// labels than segments leaves the rest plain dashes.
pub fn bottom_border(labels: &[&str], widths: &[usize], ascii: bool) -> String {
    assert!(
        labels.len() <= widths.len(),
        "at most one label per segment"
    );
    let (left, mid, right, fill) = if ascii {
        ('+', '+', '+', '-')
    } else {
        ('└', '┴', '┘', '─')
    };
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left, &mids, right, &fills, widths);
    let starts = segment_starts(widths);
    overlay_labels(&mut line, &starts, labels, fill, ascii);
    line.iter().collect()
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
/// screen (`┌`/`┐`). The shared junction is always `┬` (`+`).
pub fn pair_top(
    left_title: &str,
    left: &[usize],
    right_title: &str,
    right: &[usize],
    attached: bool,
    ascii: bool,
) -> String {
    let (widths, shared) = joined_widths(left, right);
    let (left_edge, mid, right_edge, fill) = if ascii {
        ('+', '+', '+', '-')
    } else if attached {
        ('├', '┬', '┤', '─')
    } else {
        ('┌', '┬', '┐', '─')
    };
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left_edge, &mids, right_edge, &fills, &widths);
    let starts = segment_starts(&widths);
    let shift = overlay_label(&mut line, starts[0], left_title, fill, ascii);
    let at = starts[shared + 1].saturating_add_signed(shift);
    overlay_label(&mut line, at, right_title, fill, ascii);
    line.iter().collect()
}

/// The pair underline below the pair header: each side thin or
/// heavy on its own. A mixed seam falls back to the thin `┼` (the
/// one focus rule stays readable); the shared junction is `┷`
/// when both sides are heavy, else `┼` (`+` in ASCII). The fills
/// follow each side.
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
            '┼'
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
/// side. The shared junction is `┴` (`+`); labels overlay like
/// [`bottom_border`].
pub fn pair_bottom(
    left_labels: &[&str],
    left: &[usize],
    right_labels: &[&str],
    right: &[usize],
    ascii: bool,
) -> String {
    assert!(
        left_labels.len() <= left.len(),
        "at most one label per left segment"
    );
    assert!(
        right_labels.len() <= right.len(),
        "at most one label per right segment"
    );
    let (widths, shared) = joined_widths(left, right);
    let (left_edge, mid, right_edge, fill) = if ascii {
        ('+', '+', '+', '-')
    } else {
        ('└', '┴', '┘', '─')
    };
    let mids = vec![mid; widths.len().max(1)];
    let fills = vec![fill; widths.len()];
    let mut line = rule_chars(left_edge, &mids, right_edge, &fills, &widths);
    let starts = segment_starts(&widths);
    let mut shift = 0isize;
    for (k, label) in left_labels.iter().enumerate() {
        let at = starts[k].saturating_add_signed(shift);
        shift += overlay_label(&mut line, at, label, fill, ascii);
    }
    for (k, label) in right_labels.iter().enumerate() {
        let at = starts[shared + 1 + k].saturating_add_signed(shift);
        shift += overlay_label(&mut line, at, label, fill, ascii);
    }
    line.iter().collect()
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
            top_border(title, &widths, ascii),
            header_row(&head, &widths, &aligns(cols), ascii),
            underline(&widths, false, ascii),
            body_row(&cells, &widths, &aligns(cols), &cuts(cols), ascii),
            bottom_border(&["1 more"], &widths, ascii),
        ];
        lines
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
    }

    #[test]
    fn pad_to_pads_by_display_width() {
        assert_eq!(pad_to("ab", 4), "ab  ");
        assert_eq!(pad_to("日本", 6), "日本  ");
        assert_eq!(pad_to("●", 3), "●  ");
        assert_eq!(pad_to("e\u{301}x", 4), "e\u{301}x  ");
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
            let top = top_border("Needs you (7)", &widths, ascii);
            let head = header_row(
                &["KIND", "REF", "TITLE", "AGE"],
                &widths,
                &[Align::Left, Align::Left, Align::Left, Align::Right],
                ascii,
            );
            let thin = underline(&widths, false, ascii);
            let heavy = underline(&widths, true, ascii);
            let bottom = bottom_border(&["1 more"], &widths, ascii);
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
                assert!(top.starts_with("┌─ Needs you (7) "), "{top:?}");
                assert!(top.contains('┬') && top.ends_with('┐'), "{top:?}");
                assert!(heavy.starts_with('┝') && heavy.ends_with('┥'), "{heavy:?}");
                assert!(heavy.contains('┷') && heavy.contains('━'), "{heavy:?}");
                assert!(!heavy.contains('─'), "{heavy:?}");
                assert!(thin.contains('┼'), "{thin:?}");
                assert!(bottom.starts_with("└─ 1 more "), "{bottom:?}");
            }
        }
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
            top_border("Needs you (0)", &widths, false),
            header_row(&head, &widths, &aligns(&cols), false),
            underline(&widths, false, false),
            bottom_border(&[], &widths, false),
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
        let top = top_border("A very long pane title that cannot fit", &widths, false);
        assert_eq!(display_width(top.as_str()), outer, "{top:?}");
        assert!(top.contains('…'), "{top:?}");
        assert!(!top.contains("cannot fit"), "{top:?}");
        let ascii = top_border("A very long pane title that cannot fit", &widths, true);
        assert!(ascii.is_ascii(), "{ascii:?}");
        assert!(ascii.contains('~'), "{ascii:?}");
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
                let top = top_border(shown, &widths, ascii);
                assert_eq!(display_width(top.as_str()), outer, "{title:?}");
                assert!(top.chars().all(|c| !c.is_control()), "{title:?}");
                let bottom = bottom_border(&[shown], &widths, ascii);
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
            let bottom = bottom_border(&[shown.as_str(), "R"], &widths, ascii);
            assert_eq!(display_width(bottom.as_str()), outer, "{bottom:?}");
            assert!(bottom.contains('R'), "{bottom:?}");
            let top = pair_top(shown.as_str(), &widths, "R", &widths, true, ascii);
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
            let top = pair_top("Running now (4)", &left, "Limits", &right, false, ascii);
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
            let top = pair_top("Running now (4)", &left, "Limits", &right, true, ascii);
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
            let bottom = pair_bottom(&["1 ended"], &left, &["1 more"], &right, ascii);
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
}
