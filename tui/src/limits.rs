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
use crate::constants::MISSED_DIM_AFTER;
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

/// Whether the panes render dimmed: after three missed polls the
/// panes dim but nothing blanks, so data stays on screen.
pub fn is_dimmed(missed: u32) -> bool {
    missed >= MISSED_DIM_AFTER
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

/// One metered card: its server-sent sentence, its data-problem note
/// when the backing source is unreadable, or the no-reading value.
/// Never an error and never a guessed number.
fn card_line(
    label: &str,
    sentence: Option<String>,
    missing: Option<(String, Option<String>)>,
) -> String {
    if let Some(text) = sentence {
        if !text.is_empty() {
            return format!("{label}: {text}");
        }
    }
    if let Some((section, error)) = missing.as_ref() {
        let note = words::data_problem_card_line(section, error.as_deref());
        return format!("{label}: {note}");
    }
    format!("{label}: {}", words::NOT_REPORTED)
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

/// The Limits sentences: one line per metered card, in card order.
/// Each card reads its own backing section, so a failed quota reads
/// as the provider card's note while the other cards keep theirs.
/// `meter_drawn` names whether the pane drew a provider meter: only
/// then may the provider sentence keep its tick clause.
fn limit_lines(snapshot: &Snapshot, meter_drawn: bool) -> [String; 4] {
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
        card_line(
            words::CARD_PROVIDER,
            provider,
            error_of("quota", &snapshot.quota),
        ),
        card_line(words::CARD_GITHUB, github, github_missing),
        card_line(words::CARD_SLOTS, slots, slots_missing),
        card_line(words::CARD_DISK, disk, error_of("disk", &snapshot.disk)),
    ]
}

/// The meter width both glyph sets share: ten cells, so one cell is
/// ten percent and the fill math stays exact on whole tens.
const METER_WIDTH: usize = 10;

/// The provider states that tone a meter: the server's `low` reads
/// its word back, `exhausted` reads its own. Any other state
/// (including a missing one) leaves the meter neutral, never toned
/// by a threshold in the TUI.
fn meter_tone(state: Option<&str>) -> Option<&str> {
    match state {
        Some("low") => Some("low"),
        Some("exhausted") => Some("exhausted"),
        _ => None,
    }
}

/// A neutral bar for a sent percent with the sent allowance tick:
/// unicode fills `█` over `░`, ASCII wraps `[#` over `-` in
/// brackets, and the tick reads as `|` over whichever cell it lands
/// on. Bar math is rendering, not derivation: the percent and the
/// tick both arrive ready made, and the bar only draws them.
fn meter_bar(pct: f64, tick: Option<f64>, ascii: bool) -> String {
    let width = METER_WIDTH as f64;
    let fill = (pct / 100.0 * width).round().clamp(0.0, width) as usize;
    let tick_at = tick.map(|line| (line / 100.0 * width).round().clamp(1.0, width) as usize);
    let mut cells = String::new();
    for cell in 1..=METER_WIDTH {
        if tick_at == Some(cell) {
            cells.push('|');
        } else if cell <= fill {
            cells.push(if ascii { '#' } else { '█' });
        } else {
            cells.push(if ascii { '-' } else { '░' });
        }
    }
    if ascii {
        format!("[{cells}]")
    } else {
        cells
    }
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
/// provider's sent state and marked with the server's `old data`
/// word when the server marks the reading stale. Providers sort by
/// name and windows by id, so the rows render deterministically. A
/// provider with no usable window draws no meter: no reading, no
/// invented number. The tick is the provider card's `low_pct`; with
/// none sent the bar draws without it.
fn provider_meters(snapshot: &Snapshot, ascii: bool) -> Vec<String> {
    let quota = match snapshot.quota.as_ref() {
        Some(Section::Data(quota)) => quota,
        _ => return Vec::new(),
    };
    let tick = snapshot
        .limits
        .as_ref()
        .and_then(|limits| limits.provider.low_pct)
        .filter(|line| line.is_finite());
    let mut rows = Vec::new();
    for (name, provider) in &quota.providers {
        let usable: Vec<(&String, f64)> = provider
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
        if usable.is_empty() {
            continue;
        }
        let tone = meter_tone(provider.state.as_deref())
            .map(|tone| format!(" ({tone})"))
            .unwrap_or_default();
        // The server's stale word, never a TUI threshold: only a
        // reading the server marks stale carries it.
        let old = if provider.stale == Some(true) {
            format!(", {}", words::OLD_DATA)
        } else {
            String::new()
        };
        for (window, used) in &usable {
            let label = if usable.len() == 1 {
                clean(name)
            } else {
                format!("{} ({})", clean(name), clean(window))
            };
            rows.push(format!(
                "{label} {} {} of cap{tone}{old}",
                meter_bar(*used, tick, ascii),
                pct_text(*used)
            ));
        }
    }
    rows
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

/// The pipeline counts from the server's pipeline section, in
/// `STAGES` pipeline order. The server computes the counts once and
/// the terminal reads the same field as the web dashboard, never
/// counting rows itself, so no count shows that the server did not
/// send. A stage the server never saw reads nowhere, never as a
/// guessed row. A missing, errored or partial section reads as the
/// no-reading value, never as guessed counts.
pub fn pipeline_line(snapshot: &Snapshot) -> String {
    let not_reported = format!("{}: {}", words::PIPELINE_LABEL, words::NOT_REPORTED);
    let total = match snapshot.pipeline.as_ref() {
        Some(Section::Data(value)) => value.get("total"),
        _ => None,
    };
    let Some(total) = total.and_then(|total| total.as_object()) else {
        return not_reported;
    };
    // Sized from the stages table, never a second literal: a new
    // stage compiles into a wider read, and an unknown sent stage
    // counts nowhere.
    let mut parts = Vec::with_capacity(words::STAGES.len());
    for stage in words::STAGES {
        match total.get(stage).and_then(|value| value.as_u64()) {
            Some(count) => parts.push(format!("{stage} {count}")),
            None => return not_reported,
        }
    }
    format!("{}: {}", words::PIPELINE_LABEL, parts.join(" "))
}

/// The Limits pane content rows (the Home frame adds the title):
/// the provider meters, one sentence per metered card, the starts
/// line and the pipeline counts. The verdict chips stay out: the
/// header chip line already carries them, so the screen names each
/// chip once.
pub fn home_limits_block(snapshot: &Snapshot, ascii: bool) -> Vec<String> {
    let mut rows = Vec::new();
    let meters = provider_meters(snapshot, ascii);
    rows.extend(meters.iter().cloned());
    let [provider, github, slots, disk] = limit_lines(snapshot, !meters.is_empty());
    rows.push(provider);
    rows.push(github);
    rows.push(slots);
    if let Some(starts) = starts_line(snapshot) {
        rows.push(starts);
    }
    rows.push(disk);
    rows.push(pipeline_line(snapshot));
    rows
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_version_1_key_addresses_limits() {
        let mut state = LimitsState {};
        assert_eq!(on_action(&mut state, Action::Refetch), Vec::new());
    }

    #[test]
    fn panes_stay_readable_but_dimmed_after_three_missed_polls() {
        assert!(!is_dimmed(2), "two missed polls stay bright");
        assert!(is_dimmed(3), "three missed polls dim the panes");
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
    fn limit_lines_carry_one_sentence_per_metered_card() {
        let doc = fixture_snapshot();
        let [provider, github, slots, disk] = limit_lines(&doc, true);
        assert!(
            provider.starts_with("provider: New starts use provider-a."),
            "provider sentence, got {provider:?}"
        );
        assert!(
            provider.contains("The tick marks the 90% line"),
            "the drawn meter keeps its tick clause, got {provider:?}"
        );
        assert_eq!(
            github, "github: Pacing is normal.",
            "github sentence, got {github:?}"
        );
        assert_eq!(
            slots, "slots: Room for 4 more agents.",
            "slots shows the sentence without its dangling tick clause, got {slots:?}"
        );
        assert_eq!(
            disk, "disk: The /state disk is 45% full.",
            "disk sentence, got {disk:?}"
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
    fn provider_meters_draw_the_sent_percent_with_the_sent_tick() {
        let doc = fixture_snapshot();
        let rows = provider_meters(&doc, false);
        assert_eq!(
            rows,
            vec![
                "provider-a ████░░░░|░ 42% of cap".to_string(),
                "provider-b ████████|░ 88% of cap (low), old data".to_string(),
            ],
            "unicode meters, got {rows:?}"
        );
        let rows = provider_meters(&doc, true);
        assert_eq!(
            rows,
            vec![
                "provider-a [####----|-] 42% of cap".to_string(),
                "provider-b [########|-] 88% of cap (low), old data".to_string(),
            ],
            "ascii meters, got {rows:?}"
        );
    }

    #[test]
    fn a_stale_reading_carries_the_server_word_and_a_fresh_one_does_not() {
        let doc = fixture_snapshot();
        let rows = provider_meters(&doc, false);
        assert!(
            rows[1].ends_with(", old data"),
            "the stale provider-b reading is marked, got {rows:?}"
        );
        assert!(
            !rows[0].contains("old data"),
            "the fresh provider-a reading stays unmarked, got {rows:?}"
        );
        let mut fresh = fixture_value();
        fresh["quota"]["providers"]["provider-b"]["stale"] = serde_json::json!(false);
        let fresh: Snapshot = serde_json::from_value(fresh).expect("fresh parses");
        assert!(
            provider_meters(&fresh, false)
                .iter()
                .all(|row| !row.contains("old data")),
            "a cleared stale flag clears the mark"
        );
        let mut missing = fixture_value();
        missing["quota"]["providers"]["provider-b"]
            .as_object_mut()
            .unwrap()
            .remove("stale");
        let missing: Snapshot = serde_json::from_value(missing).expect("missing parses");
        assert!(
            provider_meters(&missing, false)
                .iter()
                .all(|row| !row.contains("old data")),
            "a missing stale flag reads as fresh"
        );
    }

    #[test]
    fn meter_tone_comes_only_from_the_sent_provider_state() {
        assert_eq!(meter_tone(Some("low")), Some("low"));
        assert_eq!(meter_tone(Some("exhausted")), Some("exhausted"));
        assert_eq!(meter_tone(Some("ok")), None);
        assert_eq!(meter_tone(None), None);
        // A high percent with a calm state stays neutral: the bar
        // never tones from a threshold, and the fill clamps to the
        // width instead of running past it.
        assert_eq!(meter_bar(99.0, Some(90.0), false), "████████|█");
        assert_eq!(meter_bar(5.0, None, true), "[#---------]");
        let doc = fixture_snapshot();
        let rows = provider_meters(&doc, false);
        assert!(
            rows[0].ends_with("of cap") && !rows[0].contains('('),
            "an ok provider reads neutral, got {:?}",
            rows[0]
        );
    }

    #[test]
    fn meters_skip_providers_with_no_usable_window() {
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"] = serde_json::json!({});
        let doc: Snapshot = serde_json::from_value(value).expect("windowless parses");
        let rows = provider_meters(&doc, false);
        assert_eq!(
            rows.len(),
            1,
            "only the readable provider meters, got {rows:?}"
        );
        assert!(rows[0].starts_with("provider-b"), "got {rows:?}");
    }

    #[test]
    fn meters_name_the_window_when_a_provider_has_several() {
        let mut value = fixture_value();
        value["quota"]["providers"]["provider-a"]["windows"]["daily"] =
            serde_json::json!({"used_pct": 10.0});
        let doc: Snapshot = serde_json::from_value(value).expect("two windows parse");
        let rows = provider_meters(&doc, false);
        assert!(
            rows.iter().any(|row| row.starts_with("provider-a (daily)")),
            "windows disambiguate, got {rows:?}"
        );
        assert!(
            rows.iter()
                .any(|row| row.starts_with("provider-a (weekly)")),
            "windows disambiguate, got {rows:?}"
        );
    }

    #[test]
    fn meters_draw_no_tick_when_the_server_sends_none() {
        let mut doc = fixture_snapshot();
        if let Some(limits) = doc.limits.as_mut() {
            limits.provider.low_pct = None;
        }
        let rows = provider_meters(&doc, false);
        assert!(
            rows.iter().all(|row| !row.contains('|')),
            "no tick sent means no tick drawn, got {rows:?}"
        );
    }

    #[test]
    fn an_errored_quota_reads_as_the_provider_note_with_no_meter() {
        let mut doc = fixture_with("quota", serde_json::json!({"error": "boom"}));
        if let Some(limits) = doc.limits.as_mut() {
            limits.provider.so_what = None;
        }
        let [provider, _, _, _] = limit_lines(&doc, false);
        assert_eq!(
            provider,
            format!(
                "provider: {}",
                words::data_problem_card_line("quota", Some("boom"))
            ),
            "provider card names its short note, got {provider:?}"
        );
        assert!(
            provider_meters(&doc, false).is_empty(),
            "no reading means no meter"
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
        let [_, github, _, _] = limit_lines(&doc, false);
        assert_eq!(
            github,
            format!(
                "github: {}",
                words::data_problem_card_line("github", Some("boom"))
            ),
            "github card names its note on the shared stem, got {github:?}"
        );
        let mut unstringed = fixture_with("github", serde_json::json!({"error": 500}));
        if let Some(limits) = unstringed.limits.as_mut() {
            limits.github.so_what = None;
        }
        let [_, github, _, _] = limit_lines(&unstringed, false);
        assert_eq!(
            github,
            format!("github: {}", words::data_problem_card_line("github", None)),
            "a non-string body names no detail, got {github:?}"
        );
    }

    #[test]
    fn a_missing_limits_section_reads_as_no_reading() {
        let mut doc = fixture_snapshot();
        doc.limits = None;
        let [provider, github, slots, disk] = limit_lines(&doc, false);
        for line in [&provider, &github, &slots, &disk] {
            assert!(
                line.ends_with(words::NOT_REPORTED),
                "missing reads as no reading, got {line:?}"
            );
        }
        // The quota readings survive without the limits card, so the
        // bars still draw; only the tick is gone with the card.
        let rows = provider_meters(&doc, false);
        assert_eq!(rows.len(), 2, "bars need no limits card, got {rows:?}");
        assert!(
            rows.iter().all(|row| !row.contains('|')),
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
    fn pipeline_line_counts_every_stage_in_pipeline_order() {
        let doc = fixture_snapshot();
        assert_eq!(
            pipeline_line(&doc),
            "pipeline: queued 2 blocked 1 working 2 in review 1 fixing 1 shipping 1 merged 1",
            "pipeline counts in STAGES order"
        );
    }

    #[test]
    fn pipeline_line_ignores_stages_the_server_never_saw() {
        let mut value = fixture_value();
        value["pipeline"]["total"]["limbo"] = serde_json::json!(9);
        let doc: Snapshot = serde_json::from_value(value).expect("unknown stage parses");
        assert_eq!(
            pipeline_line(&doc),
            "pipeline: queued 2 blocked 1 working 2 in review 1 fixing 1 shipping 1 merged 1",
            "unknown stages count nowhere"
        );
    }

    #[test]
    fn an_unreadable_pipeline_reads_as_no_reading() {
        let doc = fixture_with("pipeline", serde_json::json!({"error": "boom"}));
        assert_eq!(
            pipeline_line(&doc),
            "pipeline: not reported",
            "no guessed counts on an unreadable pipeline"
        );
        let mut missing = fixture_snapshot();
        missing.pipeline = None;
        assert_eq!(
            pipeline_line(&missing),
            "pipeline: not reported",
            "no guessed counts on a missing pipeline"
        );
    }

    #[test]
    fn a_partial_pipeline_reads_as_no_reading() {
        // A total missing one stage is not a count the server sent:
        // the line reads as no reading instead of guessing the gap.
        let mut value = fixture_value();
        value["pipeline"]["total"]
            .as_object_mut()
            .unwrap()
            .remove("queued");
        let doc: Snapshot = serde_json::from_value(value).expect("partial pipeline parses");
        assert_eq!(
            pipeline_line(&doc),
            "pipeline: not reported",
            "no guessed counts on a partial pipeline"
        );
    }

    #[test]
    fn the_limits_block_orders_meters_sentences_starts_pipeline_with_no_chips() {
        let doc = fixture_snapshot();
        let rows = home_limits_block(&doc, false);
        let text = rows.join("\n");
        // The N1 rule: the header chip line already carries the
        // chips, so the block names each chip nowhere.
        assert!(
            !text.contains('['),
            "no chip brackets reach the Limits block, got {text:?}"
        );
        for marker in [
            "provider-a ████░░░░|░ 42% of cap",
            "provider-b ████████|░ 88% of cap (low), old data",
            "provider: New starts use provider-a.",
            "github: Pacing is normal.",
            "slots: Room for 4 more agents.",
            "4 of 50 starts today",
            "disk: The /state disk is 45% full.",
            "pipeline: queued 2",
        ] {
            assert!(
                text.contains(marker),
                "block names {marker:?}, got {text:?}"
            );
        }
        let positions: Vec<usize> = [
            "provider-a █",
            "provider-b █",
            "provider: New starts",
            "github: Pacing",
            "slots: Room",
            "4 of 50 starts today",
            "disk: The /state",
            "pipeline: queued",
        ]
        .iter()
        .map(|marker| text.find(marker).unwrap_or(usize::MAX))
        .collect();
        let mut ordered = positions.clone();
        ordered.sort();
        assert_eq!(positions, ordered, "block order, got {text:?}");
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
            let [_, _, slots, disk] = limit_lines(&doc, false);
            let line = if card == "slots" { slots } else { disk };
            assert_eq!(
                line,
                format!(
                    "{card}: {}",
                    words::data_problem_card_line(section, Some("boom"))
                ),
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
        let [_, _, slots, _] = limit_lines(&doc, false);
        assert!(
            !slots.contains('\u{8}'),
            "no control byte reaches a card line, got {slots:?}"
        );
    }
}
