//! The limits slot: T4 owns the verdict chips on the chip line, the
//! provider meters, the card sentences, the pipeline counts and the
//! starts line.
//!
//! T4 draws no full-screen view: the Home frame owns the Limits pane
//! geometry, and this module builds its rows. Every function here is
//! pure over the typed snapshot: panes take the model, never raw
//! JSON, and every line formats only what the server sent (docs/20,
//! T4). Server text runs through the shared `render::clean` before
//! it reaches a line, like every other pane. Nothing here derives:
//! meters draw the sent percents with the sent tick, toned only by a
//! sent state, and cards without a sent denominator show the server's
//! sentence only, never an invented number.

use crate::app::Effect;
use crate::keys::Action;
use crate::model::{Section, Snapshot};
use crate::render::clean;
use crate::words;

/// The limits pane state. No version 1 key addresses the pane, so it
/// stays empty: `Tab` moves focus through it, never into an action.
#[derive(Debug, Default)]
pub struct LimitsState {}

/// Handle one limits-group action: none exists in version 1.
pub fn on_action(_state: &mut LimitsState, _action: Action) -> Vec<Effect> {
    Vec::new()
}

/// The `{"error"}` text of one named section, when it failed to
/// build. Anything else (ready, missing) reads as no failure. The
/// detail is the server's string, cleaned at the card, or nothing
/// when the body carries no readable string.
fn error_of<T>(name: &str, section: &Option<Section<T>>) -> Option<(String, Option<String>)> {
    match section {
        Some(Section::Error { error }) => {
            let error = error.as_deref().map(clean).filter(|text| !text.is_empty());
            Some((name.to_string(), error))
        }
        _ => None,
    }
}

/// Whether a card clause names the meter tick as its own word:
/// `tickets`, `sticky`, `ticked` and friends name no tick, only the
/// bare word counts (case-insensitively), so a sentence about the
/// tick drops while any other clause survives.
fn names_tick(clause: &str) -> bool {
    clause
        .split(|c: char| !c.is_alphanumeric())
        .any(|token| token.eq_ignore_ascii_case("tick"))
}

/// Drop the tick clause from a card sentence when the pane draws no
/// meter for that card: a sentence about the tick must only appear
/// where a meter is drawn, or the tick reference dangles. A sentence
/// with no tick clause passes through untouched, trailing period and
/// all.
fn without_tick_note(sentence: &str) -> String {
    let kept: Vec<&str> = sentence
        .split(". ")
        .filter(|part| !names_tick(part))
        .collect();
    let mut out = kept.join(". ");
    if sentence.ends_with('.') && !out.is_empty() && !out.ends_with('.') {
        out.push('.');
    }
    out
}

/// One card's sentence: the server's `so_what`, or nothing when the
/// card carries no sentence or only a dangling tick reference.
fn card_sentence(so_what: Option<&str>, meter_drawn: bool) -> Option<String> {
    let sentence = clean(so_what?);
    if sentence.is_empty() {
        return None;
    }
    let sentence = if meter_drawn {
        sentence
    } else {
        without_tick_note(&sentence)
    };
    if sentence.is_empty() {
        return None;
    }
    Some(sentence)
}

/// The meter width both glyph sets share: ten cells, so one cell is
/// ten percent and the fill math stays exact on whole tens.
const METER_WIDTH: usize = 10;

/// The provider states that tone a meter: `ok` reads its check,
/// `low` its warning triangle, `exhausted` its cross. Any other
/// state (including a missing one) leaves the meter neutral, never
/// toned by a threshold in the TUI.
fn meter_tone(state: Option<&str>) -> Option<&str> {
    match state {
        Some("ok") => Some("ok"),
        Some("low") => Some("low"),
        Some("exhausted") => Some("exhausted"),
        _ => None,
    }
}

/// One meter cell: bar fill, empty track, or the allowance tick.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BarPart {
    /// Used capacity.
    Fill,
    /// The allowance tick the snapshot sends.
    Tick,
    /// Unused capacity.
    Track,
}

/// The bar cells for a sent percent with the sent allowance tick:
/// the one bar-math fact `meter_bar` and the toned segments share,
/// so the two can never disagree. The percent and the tick both
/// arrive ready made; the bar only draws them. A tick rounding to
/// cell 0 reads as no tick (like none sent), and a non-finite tick
/// never draws, so a zero, near-zero or unreadable allowance never
/// hides inside the fill over cell 1.
fn meter_parts(pct: f64, tick: Option<f64>) -> Vec<BarPart> {
    let width = METER_WIDTH as f64;
    let fill = (pct / 100.0 * width).round().clamp(0.0, width) as usize;
    let tick_at = tick
        .filter(|line| line.is_finite())
        .map(|line| (line / 100.0 * width).round().clamp(0.0, width) as usize)
        .filter(|at| *at != 0);
    (1..=METER_WIDTH)
        .map(|cell| {
            if tick_at == Some(cell) {
                BarPart::Tick
            } else if cell <= fill {
                BarPart::Fill
            } else {
                BarPart::Track
            }
        })
        .collect()
}

/// A neutral bar for a sent percent with the sent allowance tick:
/// unicode fills `█` over `░` with the `╎` tick, ASCII fills `#`
/// over `.` with the `:` tick (section 4). The live path paints
/// [`meter_segments`]; this stays as the bar-math pin for tests.
#[cfg(test)]
fn meter_bar(pct: f64, tick: Option<f64>, ascii: bool) -> String {
    meter_parts(pct, tick)
        .iter()
        .map(|part| match part {
            BarPart::Tick => {
                if ascii {
                    ':'
                } else {
                    '╎'
                }
            }
            BarPart::Fill => {
                if ascii {
                    '#'
                } else {
                    '█'
                }
            }
            BarPart::Track => {
                if ascii {
                    '.'
                } else {
                    '░'
                }
            }
        })
        .collect()
}

/// The toned bar segments: the fill reads the row's server-sent
/// tone, the track the unfocused border, the tick text. Consecutive
/// cells merge, so the draw path paints runs, not cells.
fn meter_segments(
    pct: f64,
    tick: Option<f64>,
    ascii: bool,
    tone: crate::theme::Tone,
) -> Vec<crate::table::CellSeg> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let mut segments: Vec<CellSeg> = Vec::new();
    let mut push = |text: String, tone: Tone| {
        let merge = matches!(segments.last(), Some(last) if last.tone == tone && !last.bold);
        if merge {
            segments
                .last_mut()
                .expect("merge checked the tail")
                .text
                .push_str(&text);
        } else {
            segments.push(CellSeg::plain(text, tone));
        }
    };
    for part in meter_parts(pct, tick) {
        let (mark, tone) = match part {
            BarPart::Fill => (if ascii { '#' } else { '█' }, tone),
            BarPart::Tick => (if ascii { ':' } else { '╎' }, Tone::Text),
            BarPart::Track => (if ascii { '.' } else { '░' }, Tone::Border),
        };
        push(mark.to_string(), tone);
    }
    segments
}

/// A sent percent in display form: whole reads whole, anything else
/// reads one decimal. Mirrors the server's tick text, which trims
/// the same way.
fn pct_text(pct: f64) -> String {
    if pct.fract() == 0.0 {
        format!("{:.0}%", pct)
    } else {
        format!("{pct:.1}%")
    }
}

/// One provider meter row per sent window reading: the provider
/// name, its bar, its percent of cap and the tick, toned only by the
/// One provider meter reading: the provider, the window, the sent
/// percent and the sent state, all server facts. Providers sort by
/// name and windows by id, so the rows render deterministically. A
/// provider with no usable window draws no meter: no reading, no
/// invented number.
pub struct MeterReading {
    /// The cleaned provider name.
    pub provider: String,
    /// The cleaned window id.
    pub window: String,
    /// The sent percent used.
    pub used: f64,
    /// The sent provider state (`ok`, `low`, `exhausted`, ...).
    pub state: Option<String>,
    /// Whether the server marks the reading stale.
    pub stale: bool,
}

/// The provider meter readings in render order. The tick the bar
/// draws is the provider card's `low_pct`; with none sent the bar
/// draws without it.
fn meter_readings(snapshot: &Snapshot) -> (Vec<MeterReading>, Option<f64>) {
    let quota = match snapshot.quota.as_ref() {
        Some(Section::Data(quota)) => quota,
        _ => return (Vec::new(), None),
    };
    let tick = snapshot
        .limits
        .as_ref()
        .and_then(|limits| limits.provider.low_pct)
        .filter(|line| line.is_finite());
    let mut rows = Vec::new();
    for (name, provider) in &quota.providers {
        let mut usable: Vec<(&String, f64)> = provider
            .windows
            .iter()
            .filter_map(|(window, reading)| {
                let used = reading.used_pct?;
                if !used.is_finite() {
                    return None;
                }
                Some((window, used))
            })
            .collect();
        usable.sort_by(|a, b| a.0.cmp(b.0));
        for (window, used) in usable {
            rows.push(MeterReading {
                provider: clean(name),
                window: clean(window),
                used,
                state: provider.state.clone(),
                stale: provider.stale == Some(true),
            });
        }
    }
    (rows, tick)
}

/// One windowless provider's failure note: the cleaned provider
/// name, its sent state and the server's failure note, in render
/// order. A provider with no usable window reading draws no meter;
/// this row keeps it listed with its cause instead of vanishing
/// beside the healthy meters. A recorded failure never reads as
/// healthy: the row drops the sent `ok` mark, and a server-marked
/// stale reading leads with the `old data` word, so the note never
/// passes a failed read off as fresh and the mark survives a cut.
struct ProviderNote {
    /// The cleaned provider name.
    provider: String,
    /// The sent provider state (`ok`, `low`, `exhausted`, ...).
    state: Option<String>,
    /// The cleaned failure note.
    text: String,
    /// Whether the server marks the reading stale.
    stale: bool,
    /// Whether the server records a failed read.
    failed: bool,
}

/// The failure-note rows in render order: one per provider with no
/// usable window reading (a failed reader, or windows with no
/// readable share). Providers sort by name, like the meter rows.
fn provider_notes(snapshot: &Snapshot) -> Vec<ProviderNote> {
    let quota = match snapshot.quota.as_ref() {
        Some(Section::Data(quota)) => quota,
        _ => return Vec::new(),
    };
    let mut notes = Vec::new();
    for (name, provider) in &quota.providers {
        let usable = provider
            .windows
            .values()
            .any(|reading| reading.used_pct.is_some_and(|used| used.is_finite()));
        if usable {
            continue;
        }
        notes.push(ProviderNote {
            provider: clean(name),
            state: provider.state.clone(),
            text: clean(&words::provider_failure_note(
                provider.stale_reason.as_deref(),
                provider.error.as_deref(),
            )),
            stale: provider.stale == Some(true),
            failed: provider.read_failed == Some(true),
        });
    }
    notes
}

/// The state glyph key for one meter: `ok` reads its check, `low`
/// its warning triangle, `exhausted` its cross. Any other state
/// (including a missing one) reads as a blank, never a guessed tone.
fn meter_mark(state: Option<&str>) -> &'static str {
    match state {
        Some("ok") => "ok",
        Some("low") => "warning",
        Some("exhausted") => "failed",
        _ => "",
    }
}

/// One Limits table row: meter rows carry `NAME`/`READING`/`NOTE`
/// cells, sentence rows carry `NAME` plus a reading that spans
/// `READING` and `NOTE` at 120 columns, and the starts line spans the
/// whole table. The reading is toned runs: the meter fill in the
/// row's server-sent tone, the track in the unfocused border, the
/// tick in text, the percentage bold in the tone, and the stale
/// `old data` word in err.
#[derive(Debug)]
pub struct LimitRow {
    /// The `NAME` cell, glyph gap included.
    pub name: String,
    /// The `READING` cell runs (plus the `NOTE` cell when `span` merges).
    pub reading: Vec<crate::table::CellSeg>,
    /// The `NOTE` cell (the window on meter rows, empty elsewhere).
    pub note: String,
    /// The `NOTE` cell tone: the window reads text-2.
    pub note_tone: crate::theme::Tone,
    /// How the cells span the table columns.
    pub span: LimitSpan,
    /// The row tone: the glyph and name read it; neutral, unless the
    /// server marks the provider ok, low or exhausted.
    pub tone: crate::theme::Tone,
}

/// How one Limits row spans the table columns.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LimitSpan {
    /// One cell per column.
    Cells,
    /// The reading spans `READING` and `NOTE`.
    ReadingNote,
    /// The reading spans every column.
    All,
}

impl LimitRow {
    /// The reading cell's plain text: the joined segment texts the
    /// fitter cuts and pads.
    pub fn reading_text(&self) -> String {
        self.reading
            .iter()
            .map(|seg| seg.text.as_str())
            .collect::<String>()
    }
}

/// The `NAME` cell for a card or provider: the state glyph beside the
/// name, or the blank glyph gap beside a sentence name, so the
/// readings stay aligned under one another.
fn name_cell(mark: &str, name: &str, ascii: bool) -> String {
    if mark.is_empty() {
        return format!("  {name}");
    }
    match crate::glyphs::glyph(mark) {
        Some(glyph) if ascii => format!("{} {name}", glyph.ascii),
        Some(glyph) => format!("{} {name}", glyph.unicode),
        None => format!("  {name}"),
    }
}

/// The Limits table rows in render order: the provider meters, one
/// sentence per metered card, and the starts line. The verdict chips
/// stay out: the header chip line already carries them, so the screen
/// names each chip once. A meter row reads the bar, the percent and
/// the window, marked with the server's `old data` word when the
/// server marks the reading stale; the window rides the reading below
/// 120 columns and the `NOTE` column above it. A card with no meter
/// spans its sentence, and an unreadable source reads as its
/// data-problem note, never an error and never a guessed number.
pub fn table_rows(snapshot: &Snapshot, ascii: bool, wide: bool) -> Vec<LimitRow> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let mut rows = Vec::new();
    let (meters, tick) = meter_readings(snapshot);
    let notes = provider_notes(snapshot);
    for meter in &meters {
        let name = name_cell(meter_mark(meter.state.as_deref()), &meter.provider, ascii);
        // Meters read the server-sent tone: ok, low or exhausted;
        // anything else stays neutral. The tone never comes from a
        // threshold.
        let tone = match meter_tone(meter.state.as_deref()) {
            Some("ok") => Tone::Ok,
            Some("low") => Tone::Warn,
            Some("exhausted") => Tone::Err,
            _ => Tone::Text,
        };
        let mut reading = meter_segments(meter.used, tick, ascii, tone);
        reading.push(CellSeg::plain(" ".to_string(), Tone::Text));
        reading.push(CellSeg::bold(pct_text(meter.used), tone));
        // Below 120 columns the window rides the reading; at 120 it
        // owns the note column instead. The stale word always rides
        // the reading: only a reading the server marks stale carries
        // it, never a TUI threshold, in err.
        if !wide && !meter.window.is_empty() {
            reading.push(CellSeg::plain(" ".to_string(), Tone::Text));
            reading.push(CellSeg::plain(meter.window.clone(), Tone::Dim));
        }
        if meter.stale {
            reading.push(CellSeg::plain(", ".to_string(), Tone::Text));
            reading.push(CellSeg::plain(words::OLD_DATA.to_string(), Tone::Err));
        }
        let note = if wide {
            meter.window.clone()
        } else {
            String::new()
        };
        rows.push(LimitRow {
            name,
            reading,
            note,
            note_tone: Tone::Dim,
            span: LimitSpan::Cells,
            tone,
        });
    }
    // A provider with no usable window draws no meter: its row
    // names the state mark beside the server's failure note, toned
    // only by the sent state like the meter rows. A recorded
    // failure drops the mark and the tone: a failed read never
    // reads as healthy, even when the sent state is `ok`. A
    // server-marked stale reading leads with the `old data` word,
    // ahead of the failure note, so the stale mark survives the
    // narrow `--plain` cut while the note truncates behind it.
    for note in &notes {
        let mark = if note.failed {
            ""
        } else {
            meter_mark(note.state.as_deref())
        };
        let name = name_cell(mark, &note.provider, ascii);
        let tone = if note.failed {
            Tone::Text
        } else {
            match meter_tone(note.state.as_deref()) {
                Some("ok") => Tone::Ok,
                Some("low") => Tone::Warn,
                Some("exhausted") => Tone::Err,
                _ => Tone::Text,
            }
        };
        let mut reading = Vec::new();
        if note.stale {
            reading.push(CellSeg::plain(words::OLD_DATA.to_string(), Tone::Err));
            reading.push(CellSeg::plain(", ".to_string(), Tone::Text));
        }
        reading.push(CellSeg::plain(note.text.clone(), Tone::Text));
        rows.push(LimitRow {
            name,
            reading,
            note: String::new(),
            note_tone: Tone::Dim,
            span: LimitSpan::Cells,
            tone,
        });
    }
    let sentences = card_rows(snapshot, !meters.is_empty());
    for (label, sentence) in sentences {
        let name = format!("  {label}");
        rows.push(LimitRow {
            name,
            reading: vec![CellSeg::plain(sentence, Tone::Text)],
            note: String::new(),
            note_tone: Tone::Text,
            span: if wide {
                LimitSpan::ReadingNote
            } else {
                LimitSpan::Cells
            },
            tone: Tone::Text,
        });
    }
    // The starts line reads once: the pipeline strip already names
    // it at the wide width, so the table keeps it only below that.
    if !wide {
        if let Some(starts) = starts_line(snapshot) {
            rows.push(LimitRow {
                name: String::new(),
                reading: vec![CellSeg::plain(starts, Tone::Text)],
                note: String::new(),
                note_tone: Tone::Text,
                span: LimitSpan::All,
                tone: Tone::Text,
            });
        }
    }
    rows
}

/// The four card sentences in card order: the server's `so_what`,
/// the data-problem note when the backing source is unreadable, or
/// the no-reading value. The `meter_drawn` rule keeps a tick clause
/// only where a meter is drawn (see [`card_sentence`]).
fn card_rows(snapshot: &Snapshot, meter_drawn: bool) -> [(String, String); 4] {
    let limits = snapshot.limits.as_ref();
    let provider = card_sentence(
        limits.and_then(|limits| limits.provider.so_what.as_deref()),
        meter_drawn,
    );
    let github = card_sentence(
        limits.and_then(|limits| limits.github.so_what.as_deref()),
        false,
    );
    let slots = card_sentence(
        limits.and_then(|limits| limits.slots.so_what.as_deref()),
        false,
    );
    let disk = card_sentence(
        limits.and_then(|limits| limits.disk.so_what.as_deref()),
        false,
    );
    let slots_missing = error_of("capacity", &snapshot.capacity)
        .or_else(|| error_of("drive", &snapshot.drive))
        .or_else(|| error_of("resources", &snapshot.resources));
    // The `github` panel's bare failure body, read through the one
    // model helper (never re-checked here), cleaned at the card.
    let github_missing = snapshot.github_error_detail().map(|detail| {
        let detail = detail
            .map(|text| clean(&text))
            .filter(|text| !text.is_empty());
        ("github".to_string(), detail)
    });
    [
        (
            words::CARD_PROVIDER.to_string(),
            sentence_or_note(provider, error_of("quota", &snapshot.quota)),
        ),
        (
            words::CARD_GITHUB.to_string(),
            sentence_or_note(github, github_missing),
        ),
        (
            words::CARD_SLOTS.to_string(),
            sentence_or_note(slots, slots_missing),
        ),
        (
            words::CARD_DISK.to_string(),
            sentence_or_note(disk, error_of("disk", &snapshot.disk)),
        ),
    ]
}

/// One card's reading: its sentence, its data-problem note when the
/// backing source is unreadable, or the no-reading value. Never an
/// error and never a guessed number.
fn sentence_or_note(sentence: Option<String>, missing: Option<(String, Option<String>)>) -> String {
    if let Some(text) = sentence {
        if !text.is_empty() {
            return text;
        }
    }
    if let Some((section, error)) = missing.as_ref() {
        return words::data_problem_card_line(section, error.as_deref());
    }
    words::NOT_REPORTED.to_string()
}

/// The starts line from the drive section's own counts (`N of M
/// starts today`): both numbers are server facts, only formatted.
/// Anything else (missing, errored, unreadable) leaves the line out.
pub fn starts_line(snapshot: &Snapshot) -> Option<String> {
    let drive = match snapshot.drive.as_ref() {
        Some(Section::Data(drive)) => drive,
        _ => return None,
    };
    let today = drive
        .get("starts_today")
        .and_then(|value| value.as_f64())
        .and_then(words::count_text)?;
    let max = drive
        .get("max_starts_per_day")
        .and_then(|value| value.as_f64())
        .and_then(words::count_text)?;
    Some(words::starts_line(&today, &max))
}

/// The Limits detail sentences for the focused pane: one sentence
/// per card that carries one, in card order. When Limits holds focus
/// its `so_what` sentences move to the fixed detail line, so the
/// rows never move with the selection.
pub fn detail_sentences(snapshot: &Snapshot) -> Vec<String> {
    let limits = snapshot.limits.as_ref();
    [
        limits.and_then(|limits| limits.provider.so_what.as_deref()),
        limits.and_then(|limits| limits.github.so_what.as_deref()),
        limits.and_then(|limits| limits.slots.so_what.as_deref()),
        limits.and_then(|limits| limits.disk.so_what.as_deref()),
    ]
    .into_iter()
    .filter_map(|sentence| {
        let sentence = clean(sentence?);
        if sentence.is_empty() {
            None
        } else {
            Some(sentence)
        }
    })
    .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_version_1_key_addresses_limits() {
        let mut state = LimitsState {};
        assert_eq!(on_action(&mut state, Action::Refetch), Vec::new());
    }
}

#[cfg(test)]
mod t4_tests {
    use super::*;
    use std::path::PathBuf;

    fn repo_root() -> PathBuf {
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf()
    }

    fn fixture_snapshot() -> Snapshot {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        serde_json::from_str(&text).expect("fixture deserializes")
    }

    fn fixture_value() -> serde_json::Value {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        serde_json::from_str(&text).expect("fixture parses")
    }

    fn fixture_with(section: &str, body: serde_json::Value) -> Snapshot {
        let mut value = fixture_value();
        value[section] = body;
        serde_json::from_value(value).expect("mutated fixture parses")
    }

    #[test]
    fn table_rows_carry_one_sentence_per_metered_card() {
        let doc = fixture_snapshot();
        let rows = table_rows(&doc, false, false);
        let by_name = |name: &str| {
            rows.iter()
                .find(|row| row.name == name)
                .unwrap_or_else(|| panic!("no {name:?} row, got {rows:?}"))
        };
        let provider = by_name("  provider");
        assert!(
            provider
                .reading_text()
                .starts_with("New starts use provider-a."),
            "provider sentence, got {provider:?}"
        );
        assert!(
            provider
                .reading_text()
                .contains("The tick marks the 90% line"),
            "the drawn meter keeps its tick clause, got {provider:?}"
        );
        assert_eq!(
            by_name("  github").reading_text(),
            "Pacing is normal.",
            "github sentence"
        );
        assert_eq!(
            by_name("  slots").reading_text(),
            "Room for 4 more agents.",
            "slots shows the sentence without its dangling tick clause"
        );
        assert_eq!(
            by_name("  disk").reading_text(),
            "The state disk is 45% full.",
            "disk sentence"
        );
        assert!(
            rows.iter()
                .filter(|row| !row.name.is_empty())
                .all(|row| row.span == LimitSpan::Cells),
            "narrow sentences read one cell per column, got {rows:?}"
        );
        assert_eq!(
            rows.iter().filter(|row| row.span == LimitSpan::All).count(),
            1,
            "only the starts line spans every column, got {rows:?}"
        );
        let wide = table_rows(&doc, false, true);
        assert!(
            wide.iter()
                .filter(|row| row.span == LimitSpan::Cells)
                .count()
                == 2,
            "only the meters keep separate note cells at 120, got {wide:?}"
        );
        assert!(
            wide.iter()
                .skip(2)
                .take(4)
                .all(|row| row.span == LimitSpan::ReadingNote),
            "sentences span reading and note at 120, got {wide:?}"
        );
    }

    #[test]
    fn a_windowless_provider_keeps_a_failure_note_row() {
        // provider-a's reader fails while provider-b stays healthy:
        // the Limits table keeps a row naming provider-a and its
        // failure note, so the failed provider never vanishes
        // silently beside the healthy meter.
        let mut quota = fixture_value()["quota"].clone();
        quota["providers"]["provider-a"] = serde_json::json!({
            "state": "ok",
            "windows": null,
            "read_at": 1_799_999_000.0,
            "stale": true,
            "stale_reason": "reader failed",
            "mark": null,
            "reader": "reader-a",
            "error": "boom",
            "source": "estimate",
            "read_failed": true,
            "error_trimmed": "boom",
        });
        let doc = fixture_with("quota", quota);
        let rows = table_rows(&doc, false, false);
        let note = rows
            .iter()
            .find(|row| row.name.contains("provider-a"))
            .expect("the failed provider keeps a row");
        assert!(
            note.reading_text().contains("reader failed"),
            "the row names the stale reason, got {note:?}"
        );
        assert!(
            note.reading_text().contains("boom"),
            "the row names the recorded failure, got {note:?}"
        );
        assert!(
            rows.iter().any(|row| row.name.contains("provider-b")),
            "the healthy provider keeps its meter, got {rows:?}"
        );
    }

    #[test]
    fn tick_clauses_show_only_where_a_meter_is_drawn() {
        let ticking = "Room for 4 more agents. The tick is the share the loop reserved.";
        assert_eq!(
            card_sentence(Some(ticking), true).as_deref(),
            Some(ticking),
            "a drawn meter keeps the tick clause"
        );
        assert_eq!(
            card_sentence(Some(ticking), false).as_deref(),
            Some("Room for 4 more agents."),
            "no meter drops the tick clause"
        );
        assert_eq!(
            card_sentence(Some("Pacing is normal."), false).as_deref(),
            Some("Pacing is normal."),
            "a sentence with no tick clause passes through"
        );
        assert_eq!(
            card_sentence(Some("The tick is broken."), false),
            None,
            "a lone tick clause leaves no sentence"
        );
        assert_eq!(
            card_sentence(
                Some("Room for 4 more agents. 2 tickets wait on a limit."),
                false
            )
            .as_deref(),
            Some("Room for 4 more agents. 2 tickets wait on a limit."),
            "tickets is no tick, got nothing dropped"
        );
        assert_eq!(
            card_sentence(Some("The sticky queue holds. Ticked off the list."), false).as_deref(),
            Some("The sticky queue holds. Ticked off the list."),
            "sticky and ticked name no tick"
        );
        assert_eq!(
            card_sentence(Some("Room for 4 more agents. The Tick marks 90%."), false).as_deref(),
            Some("Room for 4 more agents."),
            "the bare word drops in any case"
        );
    }

    #[test]
    fn meters_draw_the_sent_percent_with_the_sent_tick() {
        let doc = fixture_snapshot();
        let rows = table_rows(&doc, false, false);
        assert_eq!(rows[0].name, "\u{2713} provider-a");
        assert_eq!(rows[0].reading_text(), "\u{2588}\u{2588}\u{2588}\u{2588}\u{2591}\u{2591}\u{2591}\u{2591}\u{254e}\u{2591} 42% weekly");
        assert_eq!(rows[1].name, "\u{25b2} provider-b");
        assert_eq!(
            rows[1].reading_text(),
            "\u{2588}\u{2588}\u{2588}\u{2588}\u{2588}\u{2588}\u{2588}\u{2588}\u{254e}\u{2591} 88% daily, old data"
        );
        let rows = table_rows(&doc, true, false);
        assert_eq!(rows[0].name, "v provider-a");
        assert_eq!(rows[0].reading_text(), "####....:. 42% weekly");
        assert_eq!(rows[1].name, "^ provider-b");
        assert_eq!(rows[1].reading_text(), "########:. 88% daily, old data");
        let wide = table_rows(&doc, false, true);
        assert_eq!(
            wide[0].reading_text(),
            "\u{2588}\u{2588}\u{2588}\u{2588}\u{2591}\u{2591}\u{2591}\u{2591}\u{254e}\u{2591} 42%"
        );
        assert_eq!(wide[0].note, "weekly");
    }

    #[test]
    fn a_stale_reading_carries_the_server_word_and_a_fresh_one_does_not() {
        let doc = fixture_snapshot();
        let rows = table_rows(&doc, false, false);
        assert!(
            rows[1].reading_text().ends_with(", old data"),
            "the stale provider-b reading is marked, got {rows:?}"
        );
        assert!(
            !rows[0].reading_text().contains("old data"),
            "the fresh provider-a reading stays unmarked, got {rows:?}"
        );
        let mut fresh = fixture_value();
        fresh["quota"]["providers"]["provider-b"]["stale"] = serde_json::json!(false);
        let fresh: Snapshot = serde_json::from_value(fresh).expect("fresh parses");
        assert!(
            table_rows(&fresh, false, false)
                .iter()
                .all(|row| !row.reading_text().contains("old data")),
            "a cleared stale flag clears the mark"
        );
        let mut missing = fixture_value();
        missing["quota"]["providers"]["provider-b"]
            .as_object_mut()
            .unwrap()
            .remove("stale");
        let missing: Snapshot = serde_json::from_value(missing).expect("missing parses");
        assert!(
            table_rows(&missing, false, false)
                .iter()
                .all(|row| !row.reading_text().contains("old data")),
            "a missing stale flag reads as fresh"
        );
    }

    #[test]
    fn meter_tone_comes_only_from_the_sent_provider_state() {
        assert_eq!(meter_tone(Some("low")), Some("low"));
        assert_eq!(meter_tone(Some("exhausted")), Some("exhausted"));
        assert_eq!(meter_tone(Some("ok")), Some("ok"));
        assert_eq!(meter_tone(None), None);
        // A high percent with a calm state stays neutral: the bar
        // never tones from a threshold, and the fill clamps to the
        // width instead of running past it.
        assert_eq!(meter_bar(99.0, Some(90.0), false), "████████╎█");
        assert_eq!(meter_bar(5.0, None, true), "#.........");
        let doc = fixture_snapshot();
        let rows = table_rows(&doc, false, false);
        assert!(
            rows[0].name.starts_with("\u{2713} "),
            "an ok provider reads its check, got {:?}",
            rows[0].name
        );
        assert!(
            rows[1].name.starts_with("\u{25b2} "),
            "a low provider reads its warning, got {:?}",
            rows[1].name
        );
    }

    #[test]
    fn windowless_providers_draw_no_meter_but_keep_a_note_row() {
        // Windows with no readable share draw no meter, but the
        // provider stays listed with its failure note, so the
        // windowless provider never vanishes silently.
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!({});
        let doc: Snapshot = serde_json::from_value(value).expect("windowless parses");
        let rows = table_rows(&doc, false, false);
        let provided: Vec<_> = rows
            .iter()
            .filter(|row| row.span == LimitSpan::Cells && row.name.contains("provider-"))
            .collect();
        assert_eq!(
            provided.len(),
            2,
            "the meter plus the note row, got {rows:?}"
        );
        assert!(
            provided[0].name.ends_with("provider-b"),
            "the healthy provider still meters, got {rows:?}"
        );
        assert!(
            provided[1].name.ends_with("provider-a"),
            "the windowless provider keeps its note row, got {rows:?}"
        );
        assert_eq!(
            provided[1].reading_text(),
            words::NOT_REPORTED,
            "no reason sent reads as not reported, got {rows:?}"
        );
    }

    #[test]
    fn a_failed_reader_keeps_a_note_row_beside_the_healthy_meter() {
        // The live shape when a quota reader fails: `windows` is
        // null, not `{}`. The failed provider draws no meter but
        // keeps a row naming its failure note, while the healthy
        // one still meters, so one failing reader never blanks the
        // Limits pane and never vanishes silently either.
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!(null);
        value["quota"]["providers"]["provider-a"]["stale"] = serde_json::json!(true);
        value["quota"]["providers"]["provider-a"]["stale_reason"] =
            serde_json::json!("reader failed");
        value["quota"]["providers"]["provider-a"]["error"] = serde_json::json!("boom");
        let doc: Snapshot = serde_json::from_value(value).expect("null windows parse");
        let rows = table_rows(&doc, false, false);
        let provided: Vec<_> = rows
            .iter()
            .filter(|row| row.span == LimitSpan::Cells && row.name.contains("provider-"))
            .collect();
        assert_eq!(
            provided.len(),
            2,
            "the meter plus the note row, got {rows:?}"
        );
        assert!(
            provided[0].name.ends_with("provider-b"),
            "the healthy provider still meters, got {rows:?}"
        );
        assert!(
            provided[1].name.ends_with("provider-a")
                && provided[1].reading_text().contains("reader failed")
                && provided[1].reading_text().contains("boom"),
            "the failed provider names its cause, got {rows:?}"
        );
    }

    #[test]
    fn a_failed_read_never_reads_as_healthy() {
        // A failed reader with a sent state of `ok` draws no check:
        // a failed read never reads as healthy, even when the
        // server still sends the pre-failure state beside it.
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!(null);
        value["quota"]["providers"]["provider-a"]["state"] = serde_json::json!("ok");
        value["quota"]["providers"]["provider-a"]["stale"] = serde_json::json!(true);
        value["quota"]["providers"]["provider-a"]["stale_reason"] =
            serde_json::json!("reader failed");
        value["quota"]["providers"]["provider-a"]["error"] = serde_json::json!("boom");
        value["quota"]["providers"]["provider-a"]["read_failed"] = serde_json::json!(true);
        let doc: Snapshot = serde_json::from_value(value).expect("failed read parses");
        let rows = table_rows(&doc, false, false);
        let note = rows
            .iter()
            .find(|row| row.name.contains("provider-a"))
            .expect("the failed provider keeps a row");
        assert_eq!(
            note.name, "  provider-a",
            "no check beside a failed read, got {rows:?}"
        );
        assert_eq!(
            note.tone,
            crate::theme::Tone::Text,
            "no healthy tone beside a failed read, got {rows:?}"
        );
    }

    #[test]
    fn a_failed_note_marks_the_reading_as_old_data() {
        // The failure note keeps the server's stale word: a
        // stale-marked failed read names `old data`, so a failed
        // row never passes itself off as fresh.
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!(null);
        value["quota"]["providers"]["provider-a"]["stale"] = serde_json::json!(true);
        value["quota"]["providers"]["provider-a"]["stale_reason"] =
            serde_json::json!("reader failed");
        value["quota"]["providers"]["provider-a"]["error"] = serde_json::json!("boom");
        value["quota"]["providers"]["provider-a"]["read_failed"] = serde_json::json!(true);
        let doc: Snapshot = serde_json::from_value(value).expect("failed read parses");
        let rows = table_rows(&doc, false, false);
        let note = rows
            .iter()
            .find(|row| row.name.contains("provider-a"))
            .expect("the failed provider keeps a row");
        assert!(
            note.reading_text().contains(words::OLD_DATA),
            "the stale failure names old data, got {note:?}"
        );
    }

    #[test]
    fn a_stale_failure_note_leads_with_old_data() {
        // The stale word rides ahead of the failure note: at the
        // default `--plain` width the reading cell cuts on the
        // right, so a trailing mark would vanish behind the cut
        // while a leading mark stays visible.
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!(null);
        value["quota"]["providers"]["provider-a"]["stale"] = serde_json::json!(true);
        value["quota"]["providers"]["provider-a"]["stale_reason"] =
            serde_json::json!("reader failed");
        value["quota"]["providers"]["provider-a"]["error"] = serde_json::json!("boom");
        value["quota"]["providers"]["provider-a"]["read_failed"] = serde_json::json!(true);
        let doc: Snapshot = serde_json::from_value(value).expect("failed read parses");
        let rows = table_rows(&doc, false, false);
        let note = rows
            .iter()
            .find(|row| row.name.contains("provider-a"))
            .expect("the failed provider keeps a row");
        assert!(
            note.reading_text().starts_with(words::OLD_DATA),
            "old data leads the stale note, got {note:?}"
        );
    }

    #[test]
    fn meters_name_the_window_when_a_provider_has_several() {
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"]["daily"] =
            serde_json::json!({"used_pct": 10.0});
        let doc: Snapshot = serde_json::from_value(value).expect("two windows parse");
        let narrow = table_rows(&doc, false, false);
        assert!(
            narrow
                .iter()
                .any(|row| row.reading_text().contains("daily")),
            "the window rides the reading below 120, got {narrow:?}"
        );
        assert!(
            narrow
                .iter()
                .any(|row| row.reading_text().contains("weekly")),
            "every window reads its own row, got {narrow:?}"
        );
        let wide = table_rows(&doc, false, true);
        assert!(
            wide.iter()
                .any(|row| row.note == "daily" && row.name.ends_with("provider-a")),
            "the window rides the note at 120, got {wide:?}"
        );
    }

    #[test]
    fn a_zero_tick_draws_no_tick_mark() {
        // Review low from #1177: a server `low_pct` of `0.0` must not
        // draw the tick over cell 1; 0 reads as no tick, like none
        // sent, instead of hiding inside the fill.
        assert_eq!(meter_bar(50.0, Some(0.0), false), "█████░░░░░");
        assert_eq!(meter_bar(50.0, Some(0.0), true), "#####.....");
        assert_eq!(meter_bar(50.0, Some(-5.0), false), "█████░░░░░");
        // Review lows from #1666: a non-finite tick never draws (a
        // `+inf` tick must not clamp to the last cell), and a small
        // positive tick rounding to cell 0 reads as no tick.
        assert_eq!(meter_bar(50.0, Some(f64::NAN), false), "█████░░░░░");
        assert_eq!(meter_bar(50.0, Some(f64::INFINITY), false), "█████░░░░░");
        assert_eq!(
            meter_bar(50.0, Some(f64::NEG_INFINITY), false),
            "█████░░░░░"
        );
        assert_eq!(meter_bar(50.0, Some(2.0), false), "█████░░░░░");
        assert_eq!(meter_bar(50.0, Some(2.0), true), "#####.....");
    }

    #[test]
    fn meters_draw_no_tick_when_the_server_sends_none() {
        let mut doc = fixture_snapshot();
        if let Some(limits) = doc.limits.as_mut() {
            limits.provider.low_pct = None;
        }
        let rows = table_rows(&doc, false, false);
        let meters = rows
            .iter()
            .filter(|row| row.name.contains("provider-"))
            .collect::<Vec<_>>();
        assert!(!meters.is_empty(), "meters still draw, got {rows:?}");
        assert!(
            meters
                .iter()
                .all(|row| !row.reading_text().contains('\u{254e}')),
            "no tick sent means no tick drawn, got {rows:?}"
        );
    }

    #[test]
    fn an_errored_quota_reads_as_the_provider_note_with_no_meter() {
        let mut doc = fixture_with("quota", serde_json::json!({"error": "boom"}));
        if let Some(limits) = doc.limits.as_mut() {
            limits.provider.so_what = None;
        }
        let rows = table_rows(&doc, false, false);
        let provider = rows
            .iter()
            .find(|row| row.name == "  provider")
            .expect("provider card reads its note");
        assert_eq!(
            provider.reading_text(),
            words::data_problem_card_line("quota", Some("boom")),
            "provider card names its short note, got {provider:?}"
        );
        assert!(
            rows.iter().all(|row| !row.name.contains("provider-")),
            "no reading means no meter, got {rows:?}"
        );
    }

    #[test]
    fn an_errored_github_panel_reads_as_the_github_note() {
        // The card keeps the limits sentence while the panel reads;
        // when the sentence is gone the panel's bare failure body
        // reads as the card's note, through the one model helper.
        let mut doc = fixture_with("github", serde_json::json!({"error": "boom"}));
        if let Some(limits) = doc.limits.as_mut() {
            limits.github.so_what = None;
        }
        let rows = table_rows(&doc, false, false);
        let github = rows
            .iter()
            .find(|row| row.name == "  github")
            .expect("github card reads its note");
        assert_eq!(
            github.reading_text(),
            words::data_problem_card_line("github", Some("boom")),
            "github card names its note on the shared stem, got {github:?}"
        );
        let mut unstringed = fixture_with("github", serde_json::json!({"error": 500}));
        if let Some(limits) = unstringed.limits.as_mut() {
            limits.github.so_what = None;
        }
        let rows = table_rows(&unstringed, false, false);
        let github = rows
            .iter()
            .find(|row| row.name == "  github")
            .expect("github card reads its note");
        assert_eq!(
            github.reading_text(),
            words::data_problem_card_line("github", None),
            "a non-string body names no detail, got {github:?}"
        );
    }

    #[test]
    fn a_missing_limits_section_reads_as_no_reading() {
        let mut doc = fixture_snapshot();
        doc.limits = None;
        let rows = table_rows(&doc, false, false);
        for row in rows.iter().filter(|row| row.span != LimitSpan::All) {
            if row.name.contains("provider-") {
                continue;
            }
            assert_eq!(
                row.reading_text(),
                words::NOT_REPORTED,
                "missing reads as no reading, got {row:?}"
            );
        }
        // The quota readings survive without the limits card, so the
        // bars still draw; only the tick is gone with the card.
        let meters = rows
            .iter()
            .filter(|row| row.name.contains("provider-"))
            .collect::<Vec<_>>();
        assert_eq!(meters.len(), 2, "bars need no limits card, got {rows:?}");
        assert!(
            meters
                .iter()
                .all(|row| !row.reading_text().contains('\u{254e}')),
            "no tick without the limits card, got {rows:?}"
        );
    }

    #[test]
    fn starts_line_names_the_drive_counts_and_nothing_else() {
        let doc = fixture_snapshot();
        assert_eq!(
            starts_line(&doc).as_deref(),
            Some("4 of 50 starts today"),
            "the drive facts formatted"
        );
        let mut missing = fixture_snapshot();
        missing.drive = None;
        assert_eq!(starts_line(&missing), None, "missing drive leaves it out");
        let errored = fixture_with("drive", serde_json::json!({"error": "boom"}));
        assert_eq!(starts_line(&errored), None, "errored drive leaves it out");
        let mut partial = fixture_value();
        partial["drive"]
            .as_object_mut()
            .unwrap()
            .remove("max_starts_per_day");
        let partial: Snapshot = serde_json::from_value(partial).expect("partial parses");
        assert_eq!(starts_line(&partial), None, "half a pair leaves it out");
    }

    #[test]
    fn the_table_rows_order_meters_sentences_starts_with_no_chips() {
        let doc = fixture_snapshot();
        let rows = table_rows(&doc, false, false);
        // The N1 rule: the header chip line already carries the
        // chips, so the rows name no chip nowhere.
        let text = rows
            .iter()
            .map(|row| format!("{} {}", row.name, row.reading_text()))
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            !text.contains('[') && !text.contains(']'),
            "no chip brackets reach the Limits rows, got {text:?}"
        );
        assert!(
            !text.contains("pipeline:"),
            "the strip owns the pipeline counts now, got {text:?}"
        );
        let names: Vec<&str> = rows.iter().map(|row| row.name.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "\u{2713} provider-a",
                "\u{25b2} provider-b",
                "  provider",
                "  github",
                "  slots",
                "  disk",
                "",
            ],
            "meters, sentences, then the starts line, got {names:?}"
        );
        assert_eq!(
            rows.last().map(|row| (row.reading_text(), row.span)),
            Some(("4 of 50 starts today".to_string(), LimitSpan::All)),
            "the starts line spans the table, got {rows:?}"
        );
        // At the wide width the pipeline strip already names the
        // starts line, so the table reads it once by leaving it out.
        let wide_rows = table_rows(&doc, false, true);
        assert!(
            wide_rows
                .iter()
                .all(|row| row.reading_text() != "4 of 50 starts today"),
            "wide tables leave the starts line to the strip, got {wide_rows:?}"
        );
    }

    #[test]
    fn every_errored_backing_section_reads_as_its_card_note() {
        // The slots card reads the first unreadable backing section
        // in card order (capacity, then drive, then resources); the
        // disk card reads disk. Each note names the short word with
        // the card's detail; the stem sentence stays header-only.
        for (errored, card, section) in [
            ("capacity", "slots", "capacity"),
            ("drive", "slots", "drive"),
            ("resources", "slots", "resources"),
            ("disk", "disk", "disk"),
        ] {
            let mut doc = fixture_with(errored, serde_json::json!({"error": "boom"}));
            if let Some(limits) = doc.limits.as_mut() {
                limits.slots.so_what = None;
                limits.disk.so_what = None;
            }
            let rows = table_rows(&doc, false, false);
            let line = rows
                .iter()
                .find(|row| row.name == format!("  {card}"))
                .unwrap_or_else(|| panic!("no {card} row, got {rows:?}"));
            assert_eq!(
                line.reading_text(),
                words::data_problem_card_line(section, Some("boom")),
                "an errored {errored} reads as the {card} note"
            );
        }
    }

    #[test]
    fn server_text_is_cleaned_before_it_reaches_a_line() {
        let mut doc = fixture_snapshot();
        if let Some(limits) = doc.limits.as_mut() {
            limits.slots.so_what = Some("Room for 4 more agents.\u{8}".to_string());
        }
        let rows = table_rows(&doc, false, false);
        let slots = rows
            .iter()
            .find(|row| row.name == "  slots")
            .expect("slots card reads");
        assert!(
            !slots.reading_text().contains('\u{8}'),
            "no control byte reaches a card reading, got {slots:?}"
        );
    }
}
