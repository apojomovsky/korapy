//! Rendering: pure functions over `&App`, `&Theme`, `&Glyphs`.
//!
//! T1 owns the layout mapping plus stub renderers for header,
//! needs-you, agents, peek and footer. The live screens are the
//! sticky footers and the one-line as-of footer proving a real read;
//! the full Home panes land in T2. The section 6 snapshot matrix
//! for Home (80x24, 120x40, 60x20 and 40x12, in unicode, ASCII and
//! `NO_COLOR`) landed in T2 under `tests/screens/`; T1 pins the
//! 80x24 skeleton, the 40x12 boundary and the too-small screen
//! under `tests/snapshots/`, both with a bless switch.

use ratatui::backend::TestBackend;
use ratatui::layout::{Constraint, Direction, Layout};
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::Terminal;

use crate::app::{App, Footer};
use crate::layout::{breakpoint, Breakpoint};
use crate::model::Snapshot;
use crate::theme::Theme;
use crate::words;

/// Strip control and escape bytes so server text can never move the
/// cursor or the terminal state: no control byte passes, not even a
/// tab (it would shift the one-line footer layout). Peek
/// (`client::strip_peek`), the footer below, and every stub renderer
/// named for its slot ticket share this one function: T2, T3 and T5
/// format their rows through it too.
pub fn clean(text: &str) -> String {
    text.chars().filter(|c| !c.is_control()).collect()
}

/// The as-of line from the snapshot's own `now`, with the age the
/// 1 Hz ticker keeps in the footer.
fn as_of_line(app: &App) -> String {
    title_for(app.snapshot.as_ref(), app.footer_age().unwrap_or(0))
}

/// The title line for a snapshot and an as-of age: the host plus
/// the freshness the ticker keeps. T2's Home title shares this one
/// function with the footer, so the two can never disagree.
pub(crate) fn title_for(snapshot: Option<&Snapshot>, age_s: u64) -> String {
    match snapshot {
        Some(doc) => match &doc.fleet_header {
            Some(header) => {
                let host = clean(header.host.as_deref().unwrap_or(words::UNKNOWN_HOST));
                // The clock text is server text too: it runs
                // through the same clean as the host, so an
                // escape sequence in `now_iso` can never move the
                // cursor or the terminal state.
                let when = header
                    .now_iso
                    .as_deref()
                    .and_then(|iso| iso.split('T').nth(1))
                    .map(|time| clean(time.split('.').next().unwrap_or("--")))
                    .unwrap_or_else(|| "--".to_string());
                format!(
                    "{host}  {}{when}, {}",
                    words::DATA_AS_OF,
                    words::age_old(age_s)
                )
            }
            None => format!("{}  {}--", words::UNKNOWN_HOST, words::DATA_AS_OF),
        },
        None => words::NO_SNAPSHOT_YET.to_string(),
    }
}

/// The footer line: every sticky state reaches the screen. Waiting
/// names the address it is trying; down names the last-good age (or
/// `never` before the first read); the schema warning keeps the
/// as-of line beside the warning; the API refusal shows its line
/// only, never the refused data.
pub fn footer_line(app: &App) -> String {
    match &app.footer {
        Some(Footer::Waiting { addr }) => words::waiting_line(addr),
        Some(Footer::Down { .. }) if app.snapshot.is_none() => words::down_line(words::NEVER),
        Some(Footer::Down { age_s }) => words::down_line(&words::age_ago(*age_s)),
        Some(Footer::WrongToken) => words::WRONG_TOKEN.to_string(),
        Some(Footer::SchemaWarning { line, .. }) => {
            format!("{}  {line}", as_of_line(app))
        }
        Some(Footer::ApiMismatch { line }) => line.clone(),
        Some(Footer::Ok { .. }) | None => as_of_line(app),
    }
}

/// The header area: the host and freshness, shared with the title
/// line T2's Home builders print.
pub fn render_header(app: &App, _theme: Theme) -> String {
    footer_line(app)
}

/// The Needs-you pane lines joined for the buffer T5 draws: every
/// row formats only what the snapshot sent.
pub fn render_needs_you(app: &App) -> String {
    let now = app
        .snapshot
        .as_ref()
        .and_then(|doc| doc.fleet_header.as_ref())
        .and_then(|header| header.now);
    match &app.snapshot {
        Some(doc) => {
            let block = crate::home::home_needs_block(&app.home, doc, now, false);
            block.join("\n")
        }
        None => words::NEEDS_YOU_TITLE.to_string(),
    }
}

/// The Running-now pane lines joined for the buffer T5 draws:
/// snapshot order with the server-sent status word per row.
pub fn render_agents(app: &App) -> String {
    let now = app
        .snapshot
        .as_ref()
        .and_then(|doc| doc.fleet_header.as_ref())
        .and_then(|header| header.now);
    match &app.snapshot {
        Some(doc) => {
            let block = crate::home::home_agents_block(
                &app.home,
                doc,
                app.selected.as_deref(),
                now,
                false,
                false,
            );
            block.join("\n")
        }
        None => words::AGENTS_TITLE.to_string(),
    }
}

/// Stub: the peek pane (T3 owns the text, cleaned through `clean`).
pub fn render_peek(_app: &App) -> String {
    words::PEEK_TITLE.to_string()
}

/// Stub: the footer (T4 owns the chips and sentences).
pub fn render_footer(app: &App) -> String {
    footer_line(app)
}

/// Render the skeleton screen into a test backend: the too-small
/// line under 40x12, else the header stub, footer line, and hint
/// bar, so snapshot tests pin the shape.
pub fn render_skeleton(
    terminal: &mut Terminal<TestBackend>,
    app: &App,
    theme: Theme,
) -> std::io::Result<()> {
    let _ = theme;
    let line = footer_line(app);
    terminal.draw(|frame| {
        let area = frame.area();
        if breakpoint(area.width, area.height) == Breakpoint::TooSmall {
            frame.render_widget(
                Paragraph::new(words::too_small_line(area.width, area.height).as_str())
                    .wrap(Wrap { trim: false }),
                area,
            );
            return;
        }
        let areas = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Min(1), Constraint::Length(1)])
            .split(area);
        frame.render_widget(Paragraph::new(words::SKELETON_TITLE), areas[0]);
        frame.render_widget(Paragraph::new(line.as_str()), areas[1]);
    })?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::Snapshot;

    fn backend(width: u16, height: u16) -> Terminal<TestBackend> {
        Terminal::new(TestBackend::new(width, height)).unwrap()
    }

    fn snapshot_path(name: &str) -> std::path::PathBuf {
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("tests")
            .join("snapshots")
            .join(name)
    }

    fn check_snapshot(name: &str, contents: &str) {
        let path = snapshot_path(name);
        if std::env::var_os("BLESS").is_some() {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, contents).unwrap();
            return;
        }
        let expected =
            std::fs::read_to_string(&path).unwrap_or_else(|_| panic!("missing snapshot {name}"));
        assert_eq!(
            contents, expected,
            "render drift in {name} (BLESS=1 to rebless)"
        );
    }

    fn rendered(terminal: &Terminal<TestBackend>) -> String {
        let (width, height) = {
            let size = terminal.backend().buffer().area;
            (size.width, size.height)
        };
        let buffer = terminal.backend().buffer().clone();
        let mut out = String::new();
        for y in 0..height {
            let mut row = String::new();
            for x in 0..width {
                let symbol = buffer[(x, y)].symbol();
                row.push(symbol.chars().next().unwrap_or(' '));
            }
            out.push_str(row.trim_end());
            out.push('\n');
        }
        out
    }

    fn app_with_read() -> App {
        use crate::model::FleetHeader;
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now_iso: Some("2026-11-07T19:42:16.649675-03:00".to_string()),
                now: Some(1000.0),
                ..Default::default()
            }),
            ..Default::default()
        });
        app
    }

    #[test]
    fn the_footer_proves_a_real_read() {
        let mut app = app_with_read();
        app.footer = Some(Footer::Ok { age_s: 3 });
        let line = footer_line(&app);
        assert!(line.contains("host-1"), "footer names the host");
        assert!(
            line.contains("data as of 19:42:16, 3 s old"),
            "footer names the as-of read and its age, got {line:?}"
        );
        app.footer = Some(Footer::Ok { age_s: 40 });
        assert!(
            footer_line(&app).contains("40 s old"),
            "data 40 s old reads 40 s old"
        );
    }

    #[test]
    fn the_waiting_footer_names_the_address() {
        let mut app = App::default();
        app.footer = Some(Footer::Waiting {
            addr: "127.0.0.1:8420".to_string(),
        });
        let line = footer_line(&app);
        assert!(
            line.contains("no snapshot yet") && line.contains("127.0.0.1:8420"),
            "waiting names the sentence and the address, got {line:?}"
        );
    }

    #[test]
    fn the_down_footer_names_the_last_good_age() {
        let mut app = app_with_read();
        app.footer = Some(Footer::Down { age_s: 40 });
        let line = footer_line(&app);
        assert!(
            line.contains("Cannot reach the server") && line.contains("40 s ago"),
            "down names the last-good age, got {line:?}"
        );
    }

    #[test]
    fn the_down_footer_before_the_first_read_names_never() {
        let mut app = App::default();
        app.footer = Some(Footer::Down { age_s: 0 });
        assert_eq!(
            footer_line(&app),
            "Cannot reach the server; showing data from never."
        );
    }

    #[test]
    fn the_wrong_token_footer_keeps_its_sentence() {
        let mut app = app_with_read();
        app.footer = Some(Footer::WrongToken);
        assert_eq!(footer_line(&app), words::WRONG_TOKEN);
    }

    #[test]
    fn the_schema_warning_keeps_the_as_of_line_beside_it() {
        let mut app = app_with_read();
        let warning = words::schema_newer_line(10, 11);
        app.footer = Some(Footer::SchemaWarning {
            line: warning.clone(),
            age_s: 3,
        });
        let line = footer_line(&app);
        assert!(
            line.contains("data as of 19:42:16, 3 s old") && line.contains(&warning),
            "warning keeps the as-of line beside it, got {line:?}"
        );
    }

    #[test]
    fn the_api_refusal_shows_its_line_only() {
        let mut app = app_with_read();
        let refusal = words::api_mismatch_line(1, 2);
        app.footer = Some(Footer::ApiMismatch {
            line: refusal.clone(),
        });
        let line = footer_line(&app);
        assert_eq!(line, refusal, "refused data never reaches the screen");
        assert!(!line.contains("host-1"));
    }

    #[test]
    fn an_escape_in_now_iso_never_reaches_the_screen() {
        // A server clock text carrying an escape sequence renders
        // its readable prefix only: the footer cleans it first.
        let mut app = app_with_read();
        app.snapshot
            .as_mut()
            .unwrap()
            .fleet_header
            .as_mut()
            .unwrap()
            .now_iso = Some("2026-11-07T19:42:16\x1b[2J".to_string());
        app.footer = Some(Footer::Ok { age_s: 0 });
        let line = footer_line(&app);
        assert!(
            line.contains("19:42:16"),
            "the readable clock survives cleaning, got {line:?}"
        );
        assert!(
            !line.contains('\u{1b}'),
            "no escape reaches the screen, got {line:?}"
        );
    }

    #[test]
    fn control_bytes_never_reach_the_screen() {
        assert_eq!(clean("a\x1bb\x00c"), "abc");
        assert_eq!(clean("a\tb"), "ab", "not even a tab survives");
        assert!(
            clean("a\tb").chars().all(|c| !c.is_control()),
            "no control byte passes the shared sanitiser"
        );
        assert_eq!(clean("plain"), "plain");
        let mut app = app_with_read();
        app.snapshot
            .as_mut()
            .unwrap()
            .fleet_header
            .as_mut()
            .unwrap()
            .host = Some("ho\x07st-1".to_string());
        app.footer = Some(Footer::Ok { age_s: 0 });
        let line = footer_line(&app);
        assert!(
            line.contains("host-1") && !line.contains('\u{7}'),
            "the host text is cleaned, got {line:?}"
        );
    }

    /// T1 pins these skeleton shapes: the 80x24 home, the 40x12
    /// boundary, and the too-small screen. The full Home matrix
    /// lives under `tests/screens/`, pinned by the test below.
    #[test]
    fn skeleton_renders_at_80x24() {
        let mut terminal = backend(80, 24);
        let mut app = App::default();
        app.snapshot = Some(Snapshot::default());
        render_skeleton(&mut terminal, &app, Theme::Dark).unwrap();
        check_snapshot("skeleton-80x24.txt", &rendered(&terminal));
    }

    #[test]
    fn the_boundary_renders_the_skeleton_not_the_warning() {
        let mut terminal = backend(40, 12);
        let mut app = App::default();
        app.snapshot = Some(Snapshot::default());
        render_skeleton(&mut terminal, &app, Theme::Dark).unwrap();
        check_snapshot("skeleton-40x12.txt", &rendered(&terminal));
    }

    #[test]
    fn under_40x12_renders_only_the_too_small_line() {
        let mut terminal = backend(39, 12);
        render_skeleton(&mut terminal, &App::default(), Theme::Dark).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.replace('\n', " ")
                .contains("terminal too small: needs 40x12, has 39x12"),
            "too-small names the real size, got {out:?}"
        );
        check_snapshot("too-small-39x12.txt", &out);
    }

    fn screen_path(name: &str) -> std::path::PathBuf {
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("tests")
            .join("screens")
            .join(name)
    }

    fn check_screen(name: &str, contents: &str) {
        let path = screen_path(name);
        if std::env::var_os("BLESS").is_some() {
            std::fs::create_dir_all(path.parent().unwrap()).unwrap();
            std::fs::write(&path, contents).unwrap();
            return;
        }
        let expected =
            std::fs::read_to_string(&path).unwrap_or_else(|_| panic!("missing screen {name}"));
        assert_eq!(
            contents, expected,
            "render drift in {name} (BLESS=1 to rebless)"
        );
    }

    fn fixture_snapshot() -> Snapshot {
        let root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf();
        let text = std::fs::read_to_string(root.join("docs/assets/dashboard-fixture.json"))
            .expect("fixture reads");
        serde_json::from_str(&text).expect("fixture deserializes")
    }

    /// Draw Home lines into a test buffer the way the terminal
    /// would show them: one line per row, cut at the width, rows
    /// past the height dropped. T5 owns the real buffer renderer;
    /// these screens pin the Home text it will draw.
    fn draw_home(terminal: &mut Terminal<TestBackend>, lines: &[String]) {
        use ratatui::style::Style;
        terminal
            .draw(|frame| {
                let area = frame.area();
                let buffer = frame.buffer_mut();
                for (y, line) in lines.iter().enumerate() {
                    if y >= area.height as usize {
                        break;
                    }
                    let shown: String = line.chars().take(area.width as usize).collect();
                    buffer.set_string(0, y as u16, &shown, Style::default());
                }
            })
            .unwrap();
    }

    /// One Home screen: the fixture through `home_lines` at a size
    /// and glyph set. Ended rows unfold so every status word the
    /// fixture sends reaches a cell; each cell asserts its glyph
    /// beside its word, never a style alone. `NO_COLOR` drops
    /// colour only, so its screens carry the same symbols as
    /// unicode by construction, pinning that words and glyphs
    /// carry the meaning without colour.
    fn home_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::home::HomeState;
        let doc = fixture_snapshot();
        let state = HomeState {
            fold_ended: false,
            ..HomeState::default()
        };
        let lines = crate::home::home_lines(
            &state,
            Some(&doc),
            Some("agent-b2"),
            3,
            width,
            height,
            ascii,
        );
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &lines);
        let out = rendered(&terminal);
        // The drawn portion: visible rows cut at the width, so a
        // cell or marker only reaches the buffer asserts when the
        // size shows it. The full lines pin the content at every
        // size; the buffer pins what the size shows.
        let text = lines.join("\n");
        let shown = lines
            .iter()
            .take(height as usize)
            .map(|line| line.chars().take(width as usize).collect::<String>())
            .collect::<Vec<_>>()
            .join("\n");
        let cells: &[&str] = if ascii {
            &[
                "* running",
                "o quiet",
                "x lost",
                "x failed",
                "- ended",
                "! Decision",
            ]
        } else {
            &[
                "\u{25cf} running",
                "\u{25d0} quiet",
                "\u{2715} lost",
                "\u{2715} failed",
                "\u{25cb} ended",
                "\u{25c6} Decision",
            ]
        };
        let mut pinned = 0;
        for cell in cells {
            if shown.contains(cell) {
                assert!(
                    out.contains(cell),
                    "{name}: the buffer keeps the {cell:?} cell, got {out:?}"
                );
                pinned += 1;
            }
        }
        assert!(
            pinned > 0,
            "{name}: no status cell visible in the buffer, got {out:?}"
        );
        assert!(
            text.contains("7 things need you (2 running, 1 waiting, 1 held)."),
            "{name}: the verdict sentence is verbatim, got {text:?}"
        );
        assert!(
            text.contains("data as of 19:42:16, 3 s old"),
            "{name}: freshness from the snapshot now, got {text:?}"
        );
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s old",
        ] {
            let head: String = marker.chars().take(width as usize).collect();
            if shown.contains(&head) {
                assert!(
                    out.contains(&head),
                    "{name}: the buffer keeps {head:?}, got {out:?}"
                );
            }
        }
        check_screen(name, &out);
    }

    /// The T2 Home matrix: 80x24, 120x40, 60x20 and 40x12, each
    /// in unicode, ASCII and `NO_COLOR`. The text buffer carries
    /// no colour, so each nocolor screen matches its unicode twin
    /// byte for byte by construction; the committed pair pins that
    /// words and glyphs carry the meaning without colour.
    #[test]
    fn home_screens_pin_the_matrix() {
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20), (40, 12)] {
            home_screen(
                width,
                height,
                false,
                &format!("home-{width}x{height}-unicode.txt"),
            );
            home_screen(
                width,
                height,
                true,
                &format!("home-{width}x{height}-ascii.txt"),
            );
            home_screen(
                width,
                height,
                false,
                &format!("home-{width}x{height}-nocolor.txt"),
            );
        }
    }

    #[test]
    fn home_too_small_names_the_real_size() {
        use crate::home::HomeState;
        let doc = fixture_snapshot();
        let lines =
            crate::home::home_lines(&HomeState::default(), Some(&doc), None, 0, 39, 12, false);
        assert_eq!(
            lines,
            vec!["terminal too small: needs 40x12, has 39x12".to_string()]
        );
        let mut terminal = backend(39, 12);
        draw_home(&mut terminal, &lines);
        check_screen("too-small-39x12.txt", &rendered(&terminal));
    }
}
