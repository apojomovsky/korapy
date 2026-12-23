//! The two-line status bar at the bottom of every screen.
//!
//! Line one is the key bar (the existing hint bar, generated from
//! the key table) for the focused pane; while a search, filter or
//! answer prompt is open, the prompt replaces the key bar. Line two
//! is the status line of prioritised segments, fitted to the width
//! by dropping the lowest priority first.

use crate::app::App;
use crate::table::ToneSpan;

/// One status segment with its keep priority: lower `keep` reads
/// first and drops last. `pinned` segments are never dropped while
/// active (feed and search/filter). `error` paints the error tone.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Segment {
    /// Keep priority: 0 most important.
    pub keep: u8,
    /// Never dropped while active.
    pub pinned: bool,
    /// Error tone.
    pub error: bool,
    /// The segment text.
    pub text: String,
}

/// The waiting line before the first snapshot arrives, with the
/// counting seconds.
pub fn waiting_status(wait_s: u64) -> String {
    format!("waiting for the first snapshot... {wait_s}s")
}

/// The short poll-error prefix for the key bar, so a failed poll
/// cannot be missed: the direct reader's detail, the bad-answer
/// reason, or the short down/slow word with its count.
pub fn short_error(app: &App) -> Option<String> {
    match &app.footer {
        Some(crate::app::Footer::DirectError { detail, .. }) => {
            let text = crate::render::clean(detail);
            let text = text.trim();
            if text.is_empty() {
                Some("direct read failed".to_string())
            } else {
                Some(text.to_string())
            }
        }
        Some(crate::app::Footer::BadSnapshot { detail, .. }) => {
            let reason = crate::words::short_reason(detail);
            if reason.trim().is_empty() {
                Some("bad answer".to_string())
            } else {
                Some(reason)
            }
        }
        Some(crate::app::Footer::Down { .. }) => Some("down".to_string()),
        Some(crate::app::Footer::Slow { elapsed_s, .. }) => Some(format!("slow {elapsed_s}s")),
        Some(crate::app::Footer::WrongToken) => Some("wrong token".to_string()),
        Some(crate::app::Footer::ApiMismatch { line }) => {
            let text = crate::render::clean(line);
            Some(text.trim().to_string())
        }
        Some(crate::app::Footer::SchemaWarning { line, .. }) => {
            let text = crate::render::clean(line);
            Some(text.trim().to_string())
        }
        _ => None,
    }
}

/// The feed-state segment: the existing footer sentence, folded here
/// instead of duplicated. Before the first snapshot the waiting line
/// with its counting seconds reads, unless a cold failure already
/// names the outage (down, slow, bad answer or failed direct read).
fn feed_segment(app: &App) -> Option<Segment> {
    if app.snapshot.is_none()
        && matches!(
            &app.footer,
            None | Some(crate::app::Footer::Waiting { .. }) | Some(crate::app::Footer::Ok { .. })
        )
    {
        return Some(Segment {
            keep: 0,
            pinned: true,
            error: false,
            text: waiting_status(app.wait_s),
        });
    }
    let text = crate::render::footer_line(app);
    let text = text.trim().to_string();
    if text.is_empty() {
        return None;
    }
    let error = matches!(
        &app.footer,
        Some(crate::app::Footer::DirectError { .. })
            | Some(crate::app::Footer::BadSnapshot { .. })
            | Some(crate::app::Footer::Down { .. })
            | Some(crate::app::Footer::Slow { .. })
            | Some(crate::app::Footer::WrongToken)
            | Some(crate::app::Footer::ApiMismatch { .. })
    );
    Some(Segment {
        keep: 0,
        pinned: true,
        error,
        text,
    })
}

/// The loop segment: the one shared loop wording from
/// [`crate::words::loop_text`], so the status bar and the title chip
/// can never disagree. A snapshot with no loop text omits the
/// segment, never guessed.
fn loop_segment(snapshot: &crate::model::Snapshot) -> Option<Segment> {
    crate::words::loop_text(snapshot).map(|text| Segment {
        keep: 1,
        pinned: false,
        error: false,
        text,
    })
}

/// The quota-gate verdict with the GitHub budget reading, from fields
/// the snapshot already sends. A missing half is omitted; with
/// neither, the segment is omitted.
fn quota_github_segment(snapshot: &crate::model::Snapshot) -> Option<Segment> {
    let mut quota_part: Option<String> = None;
    let mut quota_error = false;
    if let Some(crate::model::Section::Data(quota)) = snapshot.quota.as_ref() {
        if !quota.providers.is_empty() {
            let mut worst: Option<(u8, String, bool)> = None;
            for (name, provider) in &quota.providers {
                let state = provider.state.as_deref().unwrap_or("");
                let severity = match state {
                    "exhausted" => 2u8,
                    "low" => 1u8,
                    _ => 0u8,
                };
                if severity == 0 {
                    continue;
                }
                let pct = provider
                    .windows
                    .values()
                    .filter_map(|window| window.used_pct)
                    .fold(None::<f64>, |best, value| {
                        Some(best.map_or(value, |held: f64| held.max(value)))
                    });
                let text = match pct {
                    Some(pct) if pct.is_finite() => {
                        format!("{} {state} {pct:.0}%", crate::render::clean(name))
                    }
                    _ => format!("{} {state}", crate::render::clean(name)),
                };
                let text = text.trim().to_string();
                if text.is_empty() {
                    continue;
                }
                if worst.as_ref().is_none_or(|(held, _, _)| severity > *held) {
                    worst = Some((severity, text, severity == 2));
                }
            }
            match worst {
                Some((_, text, error)) => {
                    quota_part = Some(text);
                    quota_error = error;
                }
                None => quota_part = Some("quota ok".to_string()),
            };
        }
    }
    let mut github_part: Option<String> = None;
    if let Some(value) = snapshot.github.as_ref() {
        if let Some(buckets) = value.get("buckets") {
            let rest = buckets.get("rest");
            let remaining = rest
                .and_then(|bucket| bucket.get("remaining"))
                .and_then(|v| v.as_u64().or_else(|| v.as_f64().map(|n| n as u64)));
            let limit = rest
                .and_then(|bucket| bucket.get("limit"))
                .and_then(|v| v.as_u64().or_else(|| v.as_f64().map(|n| n as u64)));
            if let (Some(remaining), Some(limit)) = (remaining, limit) {
                github_part = Some(format!("github {remaining}/{limit}"));
            }
        }
    }
    match (quota_part, github_part) {
        (Some(quota), Some(github)) => Some(Segment {
            keep: 2,
            pinned: false,
            error: quota_error,
            text: format!("{quota} {github}"),
        }),
        (Some(quota), None) => Some(Segment {
            keep: 2,
            pinned: false,
            error: quota_error,
            text: quota,
        }),
        (None, Some(github)) => Some(Segment {
            keep: 2,
            pinned: false,
            error: false,
            text: github,
        }),
        (None, None) => None,
    }
}

/// The disk reading, only when it is not healthy: the fullest path
/// at or past 90% full. Healthy disks stay out, and a missing or
/// unreadable section omits the segment.
fn disk_segment(snapshot: &crate::model::Snapshot) -> Option<Segment> {
    let crate::model::Section::Data(disk) = snapshot.disk.as_ref()? else {
        return None;
    };
    let paths = disk.get("paths")?.as_array()?;
    let mut worst: Option<(f64, String)> = None;
    for path in paths {
        let label = path
            .get("label")
            .and_then(|v| v.as_str())
            .or_else(|| path.get("path").and_then(|v| v.as_str()))
            .unwrap_or("");
        let Some(total) = path
            .get("total")
            .and_then(|v| v.as_u64().or_else(|| v.as_f64().map(|n| n as u64)))
            .map(|n| n as f64)
        else {
            continue;
        };
        let Some(used) = path
            .get("used")
            .and_then(|v| v.as_u64().or_else(|| v.as_f64().map(|n| n as u64)))
            .map(|n| n as f64)
        else {
            continue;
        };
        if !total.is_finite() || !used.is_finite() || total <= 0.0 {
            continue;
        }
        let pct = used / total * 100.0;
        if !pct.is_finite() {
            continue;
        }
        let label = crate::render::clean(label);
        let label = label.trim();
        if label.is_empty() {
            continue;
        }
        if worst.as_ref().is_none_or(|(held, _)| pct > *held) {
            worst = Some((pct, label.to_string()));
        }
    }
    let (pct, label) = worst?;
    if pct < 90.0 {
        return None;
    }
    Some(Segment {
        keep: 3,
        pinned: false,
        error: true,
        text: format!("disk {label} {pct:.0}% full"),
    })
}

/// The default-branch segment: the last pass's per-repo readings
/// from the drive section's `branch_readings` map, in the pass
/// summary's own words (`default branch: <repo> <reading>, ...`
/// with repos sorted). Red and unreadable paint the error tone
/// (both refuse fresh starts); running and unknown never do (the
/// gate stays open for both). A missing, empty, or unreadable map
/// omits the segment, never a guessed word; an unexpected word
/// reads as unreadable. Shares the disk tier's keep: conditional
/// gate state beside the conditional disk state, disk first, so no
/// existing priority changes.
fn branch_segment(snapshot: &crate::model::Snapshot) -> Option<Segment> {
    let crate::model::Section::Data(drive) = snapshot.drive.as_ref()? else {
        return None;
    };
    let readings = drive.get("branch_readings")?.as_object()?;
    if readings.is_empty() {
        return None;
    }
    let mut pairs: Vec<(&String, &serde_json::Value)> = readings.iter().collect();
    pairs.sort_by(|left, right| left.0.cmp(right.0));
    let mut parts = Vec::new();
    let mut error = false;
    for (repo, value) in pairs {
        let word = value.as_str().unwrap_or("unreadable");
        let word = match word {
            "green" | "red" | "running" | "unknown" | "unreadable" => word,
            _ => "unreadable",
        };
        if word == "red" || word == "unreadable" {
            error = true;
        }
        let repo = crate::render::clean(repo);
        let repo = repo.trim();
        if repo.is_empty() {
            continue;
        }
        parts.push(format!("{repo} {word}"));
    }
    if parts.is_empty() {
        return None;
    }
    Some(Segment {
        keep: 3,
        pinned: false,
        error,
        text: format!("default branch: {}", parts.join(", ")),
    })
}

/// The search/filter state, always kept while active.
fn search_segment(app: &App) -> Option<Segment> {
    let query = app.search.query.trim();
    if app.search.editing || !query.is_empty() {
        let text = format!("/{}", crate::render::clean(query));
        let text = text.trim().to_string();
        if text.is_empty() || text == "/" {
            return Some(Segment {
                keep: 4,
                pinned: true,
                error: false,
                text: "/".to_string(),
            });
        }
        return Some(Segment {
            keep: 4,
            pinned: true,
            error: false,
            text,
        });
    }
    None
}

/// The transient notice from the toast: an action result or an
/// error that fades with the toast, errors in the error tone.
fn notice_segment(app: &App) -> Option<Segment> {
    let toast = app.toast.as_ref()?;
    let text = crate::render::clean(&toast.message);
    let text = text.trim().to_string();
    if text.is_empty() {
        return None;
    }
    Some(Segment {
        keep: 5,
        pinned: false,
        error: toast.error,
        text,
    })
}

/// The mouse hint: version 1 has no mouse capture, so the hint reads
/// off. It drops first because it is a hint and not state.
fn mouse_segment() -> Option<Segment> {
    Some(Segment {
        keep: 6,
        pinned: false,
        error: false,
        text: "mouse off".to_string(),
    })
}

/// The status segments in keep-priority order. The default-branch
/// segment shares the disk tier's keep (disk first): both read only
/// when their section carries a reading, so no existing priority
/// changes.
pub fn status_segments(app: &App) -> Vec<Segment> {
    let mut segments = Vec::new();
    if let Some(segment) = feed_segment(app) {
        segments.push(segment);
    }
    if let Some(snapshot) = app.snapshot.as_ref() {
        if let Some(segment) = loop_segment(snapshot) {
            segments.push(segment);
        }
        if let Some(segment) = quota_github_segment(snapshot) {
            segments.push(segment);
        }
        if let Some(segment) = disk_segment(snapshot) {
            segments.push(segment);
        }
        if let Some(segment) = branch_segment(snapshot) {
            segments.push(segment);
        }
    }
    if let Some(segment) = search_segment(app) {
        segments.push(segment);
    }
    if let Some(segment) = notice_segment(app) {
        segments.push(segment);
    }
    if let Some(segment) = mouse_segment() {
        segments.push(segment);
    }
    segments.sort_by_key(|segment| segment.keep);
    segments
}

/// The status line fitted to the width by dropping the lowest
/// priority first. Search/filter segments are always kept while
/// active. The error flag marks a line carrying an error segment.
pub fn status_line(app: &App, width: u16) -> (String, Vec<ToneSpan>) {
    use crate::theme::Tone;
    let width = width as usize;
    if width == 0 {
        return (String::new(), Vec::new());
    }
    let mut segments = status_segments(app);
    let join = |kept: &[Segment]| {
        kept.iter()
            .map(|segment| segment.text.as_str())
            .collect::<Vec<_>>()
            .join(" | ")
    };
    while crate::table::display_width(&join(&segments)) > width {
        let drop_at = segments.iter().rposition(|segment| !segment.pinned);
        let Some(at) = drop_at else {
            break;
        };
        segments.remove(at);
    }
    let mut line = join(&segments);
    let ascii = crate::theme::resolve_ascii(app.ascii, app.ascii, app.auto_ascii);
    if crate::table::display_width(&line) > width {
        line = crate::render::truncate_line(&line, width as u16, ascii);
    }
    let mut spans = Vec::new();
    if segments.iter().any(|segment| segment.error) {
        if let Some(span) = ToneSpan::of(0, crate::table::display_width(&line), Tone::Err) {
            spans.push(span);
        }
    }
    (line, spans)
}

/// The hint bar with the short poll-error prefix, keeping the
/// hint's own tone spans: the prefix reads in the error tone, the
/// hint keeps its key styling shifted past it. Hint generation stays
/// in the key table; this only prefixes.
pub fn prefixed_hint_line(
    app: &App,
    hint: &str,
    hint_spans: &[ToneSpan],
) -> (String, Vec<ToneSpan>) {
    use crate::theme::Tone;
    let hint = hint.trim_end();
    let Some(prefix) = short_error(app) else {
        return (hint.to_string(), hint_spans.to_vec());
    };
    let prefix = prefix.trim();
    if prefix.is_empty() || hint.is_empty() {
        if prefix.is_empty() {
            return (hint.to_string(), hint_spans.to_vec());
        }
        let mut spans = Vec::new();
        if let Some(span) = ToneSpan::of(0, crate::table::display_width(prefix), Tone::Err) {
            spans.push(span);
        }
        return (prefix.to_string(), spans);
    }
    let line = format!("{prefix} | {hint}");
    let mut spans = Vec::new();
    let prefix_width = crate::table::display_width(prefix);
    let sep_width = crate::table::display_width(" | ");
    if let Some(span) = ToneSpan::of(0, prefix_width, Tone::Err) {
        spans.push(span);
    }
    for span in hint_spans {
        let start = span.start + prefix_width + sep_width;
        let end = span.end + prefix_width + sep_width;
        if let Some(shifted) = ToneSpan::of(start, end, span.tone) {
            spans.push(crate::table::ToneSpan {
                bold: span.bold,
                ..shifted
            });
        }
    }
    (line, spans)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::Footer;
    use crate::model::{FleetHeader, Snapshot};

    fn live_app() -> App {
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(1000.0),
                ..Default::default()
            }),
            ..Default::default()
        });
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app
    }

    #[test]
    fn waiting_counts_seconds_before_the_first_snapshot() {
        assert_eq!(waiting_status(7), "waiting for the first snapshot... 7s");
        let mut app = App::default();
        app.footer = Some(Footer::Waiting {
            addr: "127.0.0.1:8420".to_string(),
        });
        app.wait_s = 7;
        let (line, _) = status_line(&app, 80);
        assert!(
            line.contains("waiting for the first snapshot... 7s"),
            "waiting names the counting seconds, got {line:?}"
        );
    }

    #[test]
    fn status_drops_lowest_priority_first_and_keeps_search() {
        let mut app = live_app();
        app.search.query = "board".to_string();
        let (wide, _) = status_line(&app, 120);
        assert!(wide.contains("/board"), "wide keeps search, got {wide:?}");
        assert!(
            wide.contains("mouse"),
            "wide keeps mouse hint, got {wide:?}"
        );
        let (narrow, _) = status_line(&app, 40);
        assert!(
            narrow.contains("/board"),
            "narrow keeps search while active, got {narrow:?}"
        );
        assert!(
            !narrow.contains("mouse"),
            "narrow drops the mouse hint first, got {narrow:?}"
        );
    }

    #[test]
    fn poll_error_prefixes_the_key_bar() {
        let mut app = live_app();
        app.footer = Some(Footer::DirectError {
            detail: "exit 1".to_string(),
            age_s: 40,
        });
        // The expected frame goes through the production path:
        // the prompt while one reads, else the prefixed hint bar.
        let prompt = app.prompt_line();
        let (line, _) = match prompt {
            Some(prompt) => (prompt, Vec::new()),
            None => prefixed_hint_line(&app, "q quit  ? help", &[]),
        };
        assert!(
            line.contains("exit 1") && line.contains("q quit"),
            "poll error prefixes the key bar, got {line:?}"
        );
    }

    #[test]
    fn transient_notice_expires_with_the_toast() {
        let mut app = live_app();
        app.toast = Some(crate::popup::Toast {
            message: "copied".to_string(),
            error: false,
            ticks_left: 2,
        });
        let (line, _) = status_line(&app, 120);
        assert!(
            line.contains("copied"),
            "notice reads while the toast lives, got {line:?}"
        );
        app.toast.as_mut().expect("toast reads").ticks_left = 0;
        app.toast = None;
        let (later, _) = status_line(&app, 120);
        assert!(
            !later.contains("copied"),
            "notice expires with the toast, got {later:?}"
        );
    }

    #[test]
    fn two_lines_read_on_every_screen_size() {
        for (width, height) in [(80u16, 24u16), (100, 30), (120, 40)] {
            let app = live_app();
            let prompt = app.prompt_line();
            let (key, _) = match prompt {
                Some(prompt) => (prompt, Vec::new()),
                None => prefixed_hint_line(&app, "q quit  ? help", &[]),
            };
            let (status, _) = status_line(&app, width);
            assert!(!key.is_empty(), "{width}x{height}: key bar reads");
            assert!(!status.is_empty(), "{width}x{height}: status reads");
            assert!(
                crate::table::display_width(&status) <= width as usize,
                "{width}x{height}: status fits, got {status:?}"
            );
        }
    }

    #[test]
    fn loop_segment_matches_the_title_chip() {
        // The one shared wording: frozen wins over paused, else the
        // plan countdown, so the status bar and the title chip read
        // the same loop on one screen.
        use crate::model::Snapshot;
        use std::path::PathBuf;
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf();
        let text = std::fs::read_to_string(root.join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        let mut doc: Snapshot = serde_json::from_str(&text).expect("fixture deserializes");
        let chip = crate::home::loop_chip(&doc).expect("fixture chips a loop");
        let segment = loop_segment(&doc).expect("fixture segments a loop");
        assert_eq!(segment.text, chip, "running reads the chip countdown");
        assert!(
            segment.text.contains("next pass in"),
            "running names the countdown, got {:?}",
            segment.text
        );
        doc.holds.as_mut().expect("holds reads").loop_state.frozen = Some(true);
        doc.holds.as_mut().expect("holds reads").loop_state.paused = None;
        assert_eq!(
            loop_segment(&doc).expect("frozen segments").text,
            crate::words::LOOP_FROZEN,
            "frozen never reads as paused"
        );
        assert_eq!(
            crate::home::loop_chip(&doc).expect("frozen chips"),
            crate::words::LOOP_FROZEN,
            "chip and status agree on frozen"
        );
        doc.holds.as_mut().expect("holds reads").loop_state.frozen = Some(false);
        doc.holds.as_mut().expect("holds reads").loop_state.paused = Some(true);
        assert_eq!(
            loop_segment(&doc).expect("paused segments").text,
            crate::words::LOOP_PAUSED,
        );
        assert_eq!(
            crate::home::loop_chip(&doc).expect("paused chips"),
            crate::words::LOOP_PAUSED,
            "chip and status agree on paused"
        );
    }

    #[test]
    fn narrow_down_state_keeps_the_outage_text_over_the_loop() {
        // The accepted cost of the decided wording: the unified
        // countdown no longer fits beside the pinned outage text on
        // an 80-column down screen, so the loop segment drops and
        // the outage notice stays. Raising keep cannot change that:
        // the loop is already the last unpinned segment the fit
        // drops, while the pinned feed always survives.
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.plan = Some(crate::model::Plan {
            next_pass_in_s: Some(180.0),
            ..Default::default()
        });
        app.footer = Some(Footer::Down {
            age_s: 40,
            addr: None,
        });
        let (line, _) = status_line(&app, 80);
        assert!(
            line.contains("Cannot reach the server"),
            "narrow keeps the outage text, got {line:?}"
        );
        assert!(
            !line.contains("next pass in"),
            "narrow drops the loop countdown, got {line:?}"
        );
    }

    #[test]
    fn worst_quota_provider_wins_over_two() {
        use crate::model::{QuotaProvider, QuotaWindow};
        use std::collections::BTreeMap;
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        let mut providers = BTreeMap::new();
        providers.insert(
            "provider-a".to_string(),
            QuotaProvider {
                state: Some("low".to_string()),
                windows: [(
                    "daily".to_string(),
                    QuotaWindow {
                        used_pct: Some(88.0),
                    },
                )]
                .into_iter()
                .collect(),
                ..Default::default()
            },
        );
        providers.insert(
            "provider-b".to_string(),
            QuotaProvider {
                state: Some("exhausted".to_string()),
                windows: [(
                    "daily".to_string(),
                    QuotaWindow {
                        used_pct: Some(99.0),
                    },
                )]
                .into_iter()
                .collect(),
                ..Default::default()
            },
        );
        doc.quota = Some(crate::model::Section::Data(crate::model::Quota {
            providers,
        }));
        let segments = status_segments(&app);
        let quota = segments
            .iter()
            .find(|segment| segment.keep == 2)
            .expect("quota segment reads");
        assert!(
            quota.text.contains("provider-b") && quota.text.contains("exhausted"),
            "worst severity wins, got {quota:?}"
        );
        assert!(
            quota.error,
            "exhausted paints the error tone, got {quota:?}"
        );
    }

    #[test]
    fn quota_error_follows_state_not_provider_name() {
        use crate::model::{QuotaProvider, QuotaWindow};
        use std::collections::BTreeMap;
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        let mut providers = BTreeMap::new();
        providers.insert(
            "not-exhausted-cache".to_string(),
            QuotaProvider {
                state: Some("low".to_string()),
                windows: [(
                    "daily".to_string(),
                    QuotaWindow {
                        used_pct: Some(88.0),
                    },
                )]
                .into_iter()
                .collect(),
                ..Default::default()
            },
        );
        doc.quota = Some(crate::model::Section::Data(crate::model::Quota {
            providers,
        }));
        let segments = status_segments(&app);
        let quota = segments
            .iter()
            .find(|segment| segment.keep == 2)
            .expect("quota segment reads");
        assert!(
            quota.text.contains("not-exhausted-cache"),
            "the provider name reads, got {quota:?}"
        );
        assert!(
            !quota.error,
            "a low provider named with exhausted stays out of the error tone, got {quota:?}"
        );
    }

    #[test]
    fn fullest_disk_wins_and_healthy_omits() {
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.disk = Some(crate::model::Section::Data(serde_json::json!({
            "paths": [
                {"label": "state", "total": 100, "used": 95, "free": 5},
                {"label": "cache", "total": 100, "used": 10, "free": 90},
            ]
        })));
        let segments = status_segments(&app);
        let disk = segments
            .iter()
            .find(|segment| segment.keep == 3)
            .expect("disk segment reads past 90%");
        assert!(
            disk.text.contains("state") && disk.text.contains("95%"),
            "fullest path wins, got {disk:?}"
        );
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.disk = Some(crate::model::Section::Data(serde_json::json!({
            "paths": [
                {"label": "state", "total": 100, "used": 45, "free": 55},
            ]
        })));
        let segments = status_segments(&app);
        assert!(
            segments.iter().all(|segment| segment.keep != 3),
            "healthy disks omit the segment"
        );
    }

    #[test]
    fn cold_down_names_the_outage_instead_of_waiting() {
        let mut app = App::default();
        app.snapshot = None;
        app.wait_s = 7;
        app.footer = Some(Footer::Down {
            age_s: 40,
            addr: Some("127.0.0.1:8420".to_string()),
        });
        app.retry_in_s = 5;
        let (line, _) = status_line(&app, 120);
        assert!(
            !line.contains("waiting for the first snapshot"),
            "a cold outage never reads as waiting, got {line:?}"
        );
        assert!(
            line.contains("Cannot reach") || line.contains("down"),
            "a cold down names the outage, got {line:?}"
        );
    }

    #[test]
    fn malformed_disk_entry_does_not_hide_a_full_path() {
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.disk = Some(crate::model::Section::Data(serde_json::json!({
            "paths": [
                {"label": "state", "used": 95},
                {"label": "cache", "total": 100, "used": 99, "free": 1},
            ]
        })));
        let segments = status_segments(&app);
        let disk = segments
            .iter()
            .find(|segment| segment.keep == 3 && segment.text.contains("disk"))
            .expect("a full path still reads past a malformed entry");
        assert!(
            disk.text.contains("cache") && disk.text.contains("99%"),
            "the fullest valid path wins, got {disk:?}"
        );
    }

    fn branch_app(readings: serde_json::Value) -> App {
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.drive = Some(crate::model::Section::Data(serde_json::json!({
            "branch_readings": readings,
        })));
        app
    }

    fn branch_segment(app: &App) -> Option<Segment> {
        status_segments(app)
            .into_iter()
            .find(|segment| segment.text.starts_with("default branch:"))
    }

    #[test]
    fn branch_segment_omits_without_a_drive_section() {
        let app = live_app();
        assert!(
            branch_segment(&app).is_none(),
            "no drive section reads as no segment"
        );
    }

    #[test]
    fn branch_segment_omits_without_readings() {
        let app = branch_app(serde_json::json!({}));
        assert!(
            branch_segment(&app).is_none(),
            "an empty readings map omits the segment"
        );
    }

    #[test]
    fn branch_segment_names_every_repo_reading_in_order() {
        let app = branch_app(serde_json::json!({
            "repo-b": "green",
            "repo-a": "red",
        }));
        let segment = branch_segment(&app).expect("readings read");
        assert_eq!(
            segment.text, "default branch: repo-a red, repo-b green",
            "repos read sorted with the server words, got {segment:?}"
        );
        assert!(segment.error, "red paints the error tone");
    }

    #[test]
    fn branch_segment_marks_unreadable_as_error_but_not_running() {
        let app = branch_app(serde_json::json!({
            "repo-a": "unreadable",
            "repo-b": "running",
            "repo-c": "unknown",
        }));
        let segment = branch_segment(&app).expect("readings read");
        assert!(
            segment.text.contains("repo-a unreadable")
                && segment.text.contains("repo-b running")
                && segment.text.contains("repo-c unknown"),
            "every non-green word reads, got {segment:?}"
        );
        assert!(
            segment.error,
            "unreadable paints the error tone, got {segment:?}"
        );
        let app = branch_app(serde_json::json!({"repo-a": "running"}));
        let segment = branch_segment(&app).expect("running reads");
        assert!(
            !segment.error,
            "running never paints the error tone, got {segment:?}"
        );
        for word in ["green", "unknown"] {
            let app = branch_app(serde_json::json!({"repo-a": word}));
            let segment = branch_segment(&app).expect("a reading reads");
            assert!(
                !segment.error,
                "{word} never paints the error tone, got {segment:?}"
            );
        }
    }

    #[test]
    fn branch_segment_skips_an_empty_repo_but_keeps_its_error() {
        let app = branch_app(serde_json::json!({"": "red", "   ": "red", "repo-a": "green"}));
        let segment = branch_segment(&app).expect("the named repo still reads");
        assert_eq!(
            segment.text, "default branch: repo-a green",
            "the empty repo name is skipped, got {segment:?}"
        );
        assert!(
            segment.error,
            "a skipped red entry still paints the error tone, got {segment:?}"
        );
    }

    #[test]
    fn branch_segment_omits_when_only_empty_repos_read() {
        let app = branch_app(serde_json::json!({"": "red"}));
        assert!(
            branch_segment(&app).is_none(),
            "only empty repo names still omit the segment"
        );
    }

    #[test]
    fn branch_segment_omits_when_only_whitespace_repos_read() {
        let app = branch_app(serde_json::json!({"": "red", "   ": "red"}));
        assert!(
            branch_segment(&app).is_none(),
            "only empty or whitespace repo names still omit the segment"
        );
    }

    #[test]
    fn branch_segment_reads_an_unexpected_word_as_unreadable() {
        let app = branch_app(serde_json::json!({"repo-a": "bogus"}));
        let segment = branch_segment(&app).expect("a word still reads");
        assert!(
            segment.text.contains("repo-a unreadable"),
            "an unexpected word fails closed, got {segment:?}"
        );
        assert!(segment.error, "the fallback paints the error tone");
    }

    #[test]
    fn branch_segment_omits_without_a_map() {
        let app = branch_app(serde_json::json!(["repo-a", "green"]));
        assert!(
            branch_segment(&app).is_none(),
            "a non-map readings body omits the segment"
        );
    }

    #[test]
    fn branch_segment_reads_after_disk_on_the_shared_keep() {
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.disk = Some(crate::model::Section::Data(serde_json::json!({
            "paths": [
                {"label": "state", "total": 100, "used": 95, "free": 5},
            ]
        })));
        doc.drive = Some(crate::model::Section::Data(serde_json::json!({
            "branch_readings": {"repo-a": "red"},
        })));
        let segments = status_segments(&app);
        let disk_at = segments
            .iter()
            .position(|segment| segment.text.contains("full"))
            .expect("disk reads");
        let branch_at = segments
            .iter()
            .position(|segment| segment.text.starts_with("default branch:"))
            .expect("branch reads");
        assert!(
            disk_at < branch_at,
            "disk reads before branch on the shared keep, got {segments:?}"
        );
        assert_eq!(
            segments[disk_at].keep, segments[branch_at].keep,
            "both share the disk tier keep, got {segments:?}"
        );
    }

    #[test]
    fn branch_segment_omits_on_a_drive_error() {
        let mut app = live_app();
        let doc = app.snapshot.as_mut().expect("snapshot reads");
        doc.drive = Some(crate::model::Section::Error {
            error: Some("gone".to_string()),
        });
        assert!(
            branch_segment(&app).is_none(),
            "a failed drive section omits the segment"
        );
    }
}
