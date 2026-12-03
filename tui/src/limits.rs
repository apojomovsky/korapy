//! The limits slot: T4 owns the chip line, the limits sentences,
//! the pipeline counts and the data-problem lines.
//!
//! No version 1 key addresses the limits pane, so the stub handler
//! below answers nothing yet. The slot exists so that ticket routes
//! its keys here instead of editing `app`'s match arm. Every
//! function here is pure over the typed snapshot: panes take the
//! model, never raw JSON, and every line formats only what the
//! server sent (docs/20, T4). Server text runs through the shared
//! `render::clean` before it reaches a line, like every other pane.

use crate::app::Effect;
use crate::constants::MISSED_DIM_AFTER;
use crate::keys::Action;
use crate::model::{Holds, Plan, Section, Snapshot};
use crate::render::clean;
use crate::words;

/// The limits pane state. A later ticket grows this with the pane.
#[derive(Debug, Default)]
pub struct LimitsState {}

/// Handle one limits-group action: none exists in version 1.
pub fn on_action(_state: &mut LimitsState, _action: Action) -> Vec<Effect> {
    Vec::new()
}

/// The snapshot sections behind the verdict and limits cards: one
/// unreadable body among them prints a data-problem line, mirroring
/// the web Home view's list.
pub const HOME_SECTIONS: [&str; 12] = [
    "agents",
    "tickets",
    "needs_you",
    "quota",
    "github",
    "capacity",
    "resources",
    "disk",
    "drive",
    "plan",
    "holds",
    "attention",
];

/// Whether the panes render dimmed: after three missed polls the
/// panes dim but nothing blanks, so data stays on screen.
pub fn is_dimmed(missed: u32) -> bool {
    missed >= MISSED_DIM_AFTER
}

/// Whether a plain document value is the server's bare failure body,
/// mirroring the web's `isErrorSection`: any single-key `{"error"}`
/// body, with the detail when the value carries a readable string.
/// This is wider than `Section`, which only accepts a string error
/// (a non-string `{"error"}` body fails the whole snapshot parse):
/// the web's check is untyped too, and the current server always
/// stringifies the detail, so the gap is unreachable in practice.
fn value_is_error(value: &serde_json::Value) -> Option<String> {
    let body = value.as_object()?;
    if body.len() != 1 {
        return None;
    }
    body.get("error")?;
    Some(
        body.get("error")
            .and_then(|error| error.as_str())
            .unwrap_or("")
            .to_string(),
    )
}

/// Whether the drive record reads paused, through the snapshot's own
/// drive section. Anything else (missing, errored, unreadable) reads
/// as not paused here: the data-problem line names that section.
fn drive_paused(snapshot: &Snapshot) -> bool {
    match snapshot.drive.as_ref() {
        Some(Section::Data(value)) => value
            .as_object()
            .and_then(|drive| drive.get("paused"))
            .and_then(|paused| paused.as_bool())
            .unwrap_or(false),
        _ => false,
    }
}

/// The loop chip from the holds loop record, the drive record and
/// the plan countdown, mirroring the web `loopChip` order: a
/// paused or frozen loop names the pause, then a paused drive,
/// and only the running countdown reads `plan`. A panel with no
/// reading carries no chip, never a guessed one.
pub fn loop_chip(
    holds: Option<&Holds>,
    plan: Option<&Plan>,
    drive_holds_pause: bool,
) -> Option<String> {
    let loop_paused = holds.is_some_and(|holds| {
        holds.loop_state.paused == Some(true) || holds.loop_state.frozen == Some(true)
    });
    if loop_paused || drive_holds_pause {
        return Some(words::LOOP_PAUSED.to_string());
    }
    plan.and_then(|plan| plan.next_pass_in_s)
        .map(words::loop_running_chip)
}

/// The chip line: the loop chip plus every limits verdict chip the
/// server sent, each in brackets, in document order. Chips carry no
/// counts the server did not send; a chip the tone table never saw
/// stays off the screen, like the web's verdict filter. The server
/// repeats the loop pause inside the verdict (`_held_chips` emits
/// `Loop paused` / `Loop frozen`), so when the derived pause chip
/// shows those two server texts stay off: the pause still reads
/// once, and the `N ticket(s) held` chips keep their place.
pub fn chip_line(snapshot: &Snapshot) -> String {
    let loop_chip = loop_chip(
        snapshot.holds.as_ref(),
        snapshot.plan.as_ref(),
        drive_paused(snapshot),
    );
    let mut chips: Vec<String> = Vec::new();
    if let Some(chip) = loop_chip.as_deref() {
        chips.push(format!("[{chip}]"));
    }
    if let Some(limits) = snapshot.limits.as_ref() {
        for chip in &limits.verdict {
            if !matches!(chip.tone.as_deref(), Some("ok" | "warn" | "held")) {
                continue;
            }
            if let Some(text) = chip.text.as_deref() {
                let text = clean(text);
                if text.is_empty() {
                    continue;
                }
                // The duplication only exists when the pause shows:
                // a running countdown never coincides with a server
                // loop chip, so a verbatim pause text then stays on
                // the line like any other server-sent chip.
                if loop_chip.as_deref() == Some(words::LOOP_PAUSED)
                    && (text == "Loop paused" || text == "Loop frozen")
                {
                    continue;
                }
                chips.push(format!("[{text}]"));
            }
        }
    }
    chips.join(" ")
}

/// One data-problem line per unreadable source behind the verdict
/// and limits cards, in `HOME_SECTIONS` order. Missing sections read
/// as no reading, never as a failure: only a built `{"error"}` body
/// prints a line. `github` is a panel section holding a plain
/// document, so its error body reads through the same `{"error"}`
/// rule in its `HOME_SECTIONS` position, mirroring the web's
/// `problemNotices` loop.
pub fn data_problem_lines(snapshot: &Snapshot) -> Vec<String> {
    let mut lines = Vec::new();
    for section in HOME_SECTIONS {
        let is_error = if section == "github" {
            snapshot
                .github
                .as_ref()
                .is_some_and(|github| value_is_error(github).is_some())
        } else {
            snapshot.section_is_error(section)
        };
        if is_error {
            lines.push(words::data_problem_home_line(section));
        }
    }
    lines
}

/// The `{"error"}` text of one named section, when it failed to
/// build. Anything else (ready, missing) reads as no failure.
fn section_error(
    name: &str,
    section: &Option<Section<serde_json::Value>>,
) -> Option<(String, Option<String>)> {
    match section {
        Some(Section::Error { error }) => {
            let error = clean(error);
            let error = if error.is_empty() { None } else { Some(error) };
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
    so_what: Option<&str>,
    missing: Option<(String, Option<String>)>,
) -> String {
    if let Some(text) = so_what {
        let text = clean(text);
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

/// The Limits sentences: one line per metered card, in card order.
/// Each card reads its own backing section, so a failed quota reads
/// as the provider card's note while the other cards keep theirs.
pub fn limit_lines(snapshot: &Snapshot) -> Vec<String> {
    let limits = snapshot.limits.as_ref();
    let provider = limits.and_then(|limits| limits.provider.so_what.as_deref());
    let github = limits.and_then(|limits| limits.github.so_what.as_deref());
    let slots = limits.and_then(|limits| limits.slots.so_what.as_deref());
    let disk = limits.and_then(|limits| limits.disk.so_what.as_deref());
    let slots_missing = section_error("capacity", &snapshot.capacity)
        .or_else(|| section_error("drive", &snapshot.drive))
        .or_else(|| section_error("resources", &snapshot.resources));
    let github_missing = snapshot
        .github
        .as_ref()
        .and_then(value_is_error)
        .map(|error| {
            let error = if error.is_empty() { None } else { Some(error) };
            ("github".to_string(), error)
        });
    vec![
        card_line(
            words::CARD_PROVIDER,
            provider,
            section_error("quota", &snapshot.quota),
        ),
        card_line(words::CARD_GITHUB, github, github_missing),
        card_line(words::CARD_SLOTS, slots, slots_missing),
        card_line(
            words::CARD_DISK,
            disk,
            section_error("disk", &snapshot.disk),
        ),
    ]
}

/// The pipeline counts from the tickets stages, in `STAGES` pipeline
/// order. An unreadable or missing tickets section reads as the
/// no-reading value, never as guessed counts.
pub fn pipeline_line(snapshot: &Snapshot) -> String {
    let rows = match snapshot.tickets.as_ref() {
        Some(Section::Data(value)) => value.as_array(),
        _ => None,
    };
    let Some(rows) = rows else {
        return format!("{}: {}", words::PIPELINE_LABEL, words::NOT_REPORTED);
    };
    let mut counts = [0u64; 7];
    for row in rows {
        let stage = row
            .get("stage")
            .and_then(|stage| stage.as_str())
            .unwrap_or("");
        if let Some(index) = words::STAGES.iter().position(|known| *known == stage) {
            counts[index] += 1;
        }
    }
    let parts: Vec<String> = words::STAGES
        .iter()
        .zip(counts)
        .map(|(stage, count)| format!("{stage} {count}"))
        .collect();
    format!("{}: {}", words::PIPELINE_LABEL, parts.join(" "))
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
    use crate::model::VerdictChip;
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

    fn fixture_with_error(section: &str) -> Snapshot {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value[section] = serde_json::json!({"error": "boom"});
        serde_json::from_value(value).expect("error shape parses")
    }

    #[test]
    fn chip_line_names_the_loop_and_every_verdict_chip() {
        let doc = fixture_snapshot();
        let line = chip_line(&doc);
        assert!(
            line.contains("[Loop running, next pass in 3 min]"),
            "chip line names the loop countdown, got {line:?}"
        );
        for chip in [
            "[2 tickets wait on a limit]",
            "[1 reading too old to trust]",
            "[1 ticket held]",
        ] {
            assert!(
                line.contains(chip),
                "chip line names {chip:?}, got {line:?}"
            );
        }
    }

    #[test]
    fn limit_lines_carry_one_sentence_per_metered_card() {
        let doc = fixture_snapshot();
        let lines = limit_lines(&doc);
        assert_eq!(lines.len(), 4, "one line per metered card, got {lines:?}");
        let joined = lines.join("\n");
        assert!(
            joined.contains("New starts use provider-a."),
            "provider sentence, got {joined:?}"
        );
        assert!(
            joined.contains("Pacing is normal."),
            "github sentence, got {joined:?}"
        );
        assert!(
            joined.contains("Room for 4 more agents."),
            "slots sentence, got {joined:?}"
        );
        assert!(
            joined.contains("The /state disk is 45% full."),
            "disk sentence, got {joined:?}"
        );
    }

    #[test]
    fn pipeline_line_counts_every_stage_in_pipeline_order() {
        let doc = fixture_snapshot();
        let line = pipeline_line(&doc);
        assert_eq!(
            line, "pipeline: queued 2 blocked 1 working 2 in review 1 fixing 1 shipping 1 merged 1",
            "pipeline counts in STAGES order, got {line:?}"
        );
    }

    #[test]
    fn an_error_section_reads_as_its_data_problem_line() {
        let mut doc = fixture_with_error("quota");
        // The server derives the sentences from its sections, so a
        // failed quota arrives with no provider sentence (limits.py
        // reads unusable inputs as no sentence): model that pair.
        if let Some(limits) = doc.limits.as_mut() {
            limits.provider.so_what = None;
        }
        let lines = data_problem_lines(&doc);
        assert_eq!(
            lines.len(),
            1,
            "one line per unreadable source, got {lines:?}"
        );
        assert!(
            lines[0].contains("Data problem")
                && lines[0].contains("quota")
                && lines[0].contains("failed to build"),
            "quota error reads as its data-problem note, got {:?}",
            lines[0]
        );
        let limits = limit_lines(&doc);
        let provider = limits
            .iter()
            .find(|line| line.starts_with("provider:"))
            .expect("provider line stays");
        assert!(
            provider.contains("Data problem") && provider.contains("quota"),
            "provider card reads its data-problem note, got {provider:?}"
        );
    }

    #[test]
    fn errored_tickets_read_as_no_pipeline_reading() {
        let doc = fixture_with_error("tickets");
        let problems = data_problem_lines(&doc);
        assert!(
            problems.iter().any(|line| line.contains("tickets")),
            "tickets error names its section, got {problems:?}"
        );
        assert_eq!(
            pipeline_line(&doc),
            "pipeline: not reported",
            "no guessed counts on an unreadable pipeline"
        );
    }

    #[test]
    fn every_error_section_parses_and_reports_like_the_web() {
        // The nine `ERROR_SECTIONS` from `snapshot.py`: each must
        // deserialize as the error variant, never a parse failure.
        // Eight of them print a data-problem line; `projects` prints
        // none, matching the web Home view whose `HOME_SECTIONS`
        // list (the parity test above) names no `projects` either.
        // `github` is a panel section, but the web checks it for an
        // error body too, so the TUI names it through the same rule.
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
            "github",
        ] {
            let doc = fixture_with_error(section);
            let problems = data_problem_lines(&doc);
            if section == "projects" {
                assert!(
                    doc.section_is_error(section),
                    "{section} error body parses as the error variant"
                );
                assert!(
                    problems.iter().all(|line| !line.contains(section)),
                    "{section} names no line like the web, got {problems:?}"
                );
            } else {
                assert!(
                    problems.iter().any(|line| line.contains(section)),
                    "{section} error names its section, got {problems:?}"
                );
            }
        }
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
            let problems = data_problem_lines(&doc);
            assert!(
                problems.iter().all(|line| !line.contains(section)),
                "{section} unknown names no line, got {problems:?}"
            );
        }
        // The unknown `limits` shape leaves all four cards without a
        // reading, and the loop chip without a paused drive or loop
        // still names the plan countdown.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["limits"] = serde_json::Value::Null;
        let doc: Snapshot = serde_json::from_value(value).expect("missing limits parses");
        let lines = limit_lines(&doc);
        assert!(
            lines.iter().all(|line| line.ends_with(words::NOT_REPORTED)),
            "unknown limits read as no reading, got {lines:?}"
        );
        assert_eq!(
            chip_line(&doc),
            "[Loop running, next pass in 3 min]",
            "unknown limits keep the loop countdown"
        );
    }

    #[test]
    fn a_paused_loop_without_a_plan_still_chips_paused() {
        // The web `loopChip` names the holds pause before it ever
        // reads `plan`: a missing plan section must not drop the
        // paused chip.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["holds"]["loop"]["paused"] = serde_json::json!(true);
        value["plan"] = serde_json::Value::Null;
        let doc: Snapshot = serde_json::from_value(value).expect("plan-less pause parses");
        assert!(doc.plan.is_none(), "plan reads as missing");
        let line = chip_line(&doc);
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "paused loop with no plan still chips paused, got {line:?}"
        );
    }

    #[test]
    fn a_paused_drive_without_holds_still_chips_paused() {
        // Same rule for the drive pause when `holds` itself is
        // missing: the web names the pause with no plan needed.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["holds"] = serde_json::Value::Null;
        value["drive"]["paused"] = serde_json::json!(true);
        let doc: Snapshot = serde_json::from_value(value).expect("holds-less pause parses");
        assert!(doc.holds.is_none(), "holds reads as missing");
        let line = chip_line(&doc);
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "paused drive with no holds still chips paused, got {line:?}"
        );
    }

    #[test]
    fn panes_stay_readable_but_dimmed_after_three_missed_polls() {
        assert!(!is_dimmed(2), "two missed polls stay bright");
        assert!(is_dimmed(3), "three missed polls dim the panes");
        let doc = fixture_with_error("disk");
        let lines = data_problem_lines(&doc);
        assert!(
            lines.iter().any(|line| line.contains("disk")),
            "dimmed data still names its section, got {lines:?}"
        );
        assert!(
            !limit_lines(&doc).is_empty() && !chip_line(&doc).is_empty(),
            "dimmed data never blanks: chips and sentences stay"
        );
    }

    #[test]
    fn home_sections_match_the_web_home_view() {
        let text = std::fs::read_to_string(repo_root().join("src/korapy/web/next/home.js"))
            .expect("home.js reads");
        let start = text.find("HOME_SECTIONS").expect("HOME_SECTIONS named");
        let rest = &text[start..];
        let end = rest.find(']').expect("HOME_SECTIONS closes");
        let slice = &rest[..end];
        for section in HOME_SECTIONS {
            assert!(
                slice.contains(&format!("\"{section}\"")),
                "the web Home reads {section}"
            );
        }
    }

    #[test]
    fn a_paused_drive_chips_paused_like_the_web() {
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["drive"]["paused"] = serde_json::json!(true);
        let doc: Snapshot = serde_json::from_value(value).expect("paused drive parses");
        let line = chip_line(&doc);
        assert!(
            line.contains("[Loop paused]") && !line.contains("next pass"),
            "a drive pause reads paused where the web says paused, got {line:?}"
        );
    }

    #[test]
    fn a_paused_loop_chips_paused_and_unknown_tones_stay_off() {
        let mut doc = fixture_snapshot();
        if let Some(holds) = doc.holds.as_mut() {
            holds.loop_state.paused = Some(true);
        }
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(VerdictChip {
                tone: Some("brand-new".to_string()),
                text: Some("a tone the table never saw".to_string()),
            });
            limits.verdict.push(VerdictChip {
                tone: None,
                text: Some("a chip with no tone".to_string()),
            });
        }
        let line = chip_line(&doc);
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
        let mut doc = fixture_snapshot();
        if let Some(holds) = doc.holds.as_mut() {
            holds.loop_state.paused = Some(true);
        }
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop paused".to_string()),
            });
            limits.verdict.push(VerdictChip {
                tone: Some("held".to_string()),
                text: Some("1 ticket held".to_string()),
            });
        }
        let line = chip_line(&doc);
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
        let mut doc = fixture_snapshot();
        if let Some(holds) = doc.holds.as_mut() {
            holds.loop_state.paused = None;
            holds.loop_state.frozen = Some(true);
        }
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop frozen".to_string()),
            });
        }
        let line = chip_line(&doc);
        assert!(
            line.contains("[Loop paused]") && !line.contains("Loop frozen"),
            "frozen names the pause once, got {line:?}"
        );
    }

    #[test]
    fn a_running_loop_keeps_a_verbatim_pause_text_it_did_not_derive() {
        // The skip only applies when the derived chip is present: a
        // running loop leaves a server `Loop paused` text alone.
        let mut doc = fixture_snapshot();
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(VerdictChip {
                tone: Some("held".to_string()),
                text: Some("Loop paused".to_string()),
            });
        }
        let line = chip_line(&doc);
        assert!(
            line.contains("next pass") && line.contains("[Loop paused]"),
            "no derived chip means no skip, got {line:?}"
        );
    }

    #[test]
    fn the_github_line_prints_in_home_sections_position() {
        // The web `problemNotices` loop walks `HOME_SECTIONS` in
        // order, so a `github` error body prints 5th, after `quota`.
        let text = std::fs::read_to_string(repo_root().join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut value: serde_json::Value = serde_json::from_str(&text).expect("fixture parses");
        value["quota"] = serde_json::json!({"error": "boom"});
        value["github"] = serde_json::json!({"error": "boom"});
        let doc: Snapshot = serde_json::from_value(value).expect("error shapes parse");
        let lines = data_problem_lines(&doc);
        assert_eq!(lines.len(), 2, "one line per failed source, got {lines:?}");
        assert!(
            lines[0].contains("quota") && lines[1].contains("github"),
            "github prints in HOME_SECTIONS position, got {lines:?}"
        );
    }

    #[test]
    fn a_missing_limits_section_reads_as_no_reading() {
        let mut doc = fixture_snapshot();
        doc.limits = None;
        let lines = limit_lines(&doc);
        assert_eq!(lines.len(), 4, "four cards stay, got {lines:?}");
        assert!(
            lines.iter().all(|line| line.ends_with(words::NOT_REPORTED)),
            "missing reads as no reading, got {lines:?}"
        );
        assert_eq!(chip_line(&doc), "[Loop running, next pass in 3 min]");
    }

    #[test]
    fn server_text_is_cleaned_before_it_reaches_a_line() {
        let mut doc = fixture_snapshot();
        if let Some(limits) = doc.limits.as_mut() {
            limits.verdict.push(VerdictChip {
                tone: Some("warn".to_string()),
                text: Some("ho\x1bst-1".to_string()),
            });
        }
        let line = chip_line(&doc);
        assert!(
            !line.contains('\u{8}'),
            "no control byte reaches the chip line, got {line:?}"
        );
    }
}
