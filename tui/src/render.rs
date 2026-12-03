//! Rendering: pure functions over `&App`, `&Theme`, `&Glyphs`.
//!
//! T1 owns the layout mapping plus stub renderers for header,
//! needs-you, agents, peek and footer. The live screens are the
//! sticky footers and the one-line as-of footer proving a real read;
//! the full Home panes land in T2. The section 6 snapshot matrix
//! (120x40, 60x20, ASCII, `NO_COLOR`) lands in T5 with the full
//! panes; T1 pins the 80x24 skeleton, the 40x12 boundary and the
//! too-small screen below, with a bless switch.

use ratatui::backend::TestBackend;
use ratatui::layout::{Constraint, Direction, Layout};
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::Terminal;

use crate::app::{App, Footer};
use crate::layout::{breakpoint, Breakpoint};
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
    let age_s = app.footer_age().unwrap_or(0);
    match &app.snapshot {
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

/// Stub: the header area renders the host and freshness.
pub fn render_header(app: &App, _theme: Theme) -> String {
    // T2 formats its rows through `clean`, like the footer does.
    footer_line(app)
}

/// Stub: the Needs-you pane (T2 owns the rows).
pub fn render_needs_you(_app: &App) -> String {
    // T2 formats its rows through `clean`, like the footer does.
    words::NEEDS_YOU_TITLE.to_string()
}

/// Stub: the Running-now pane (T2 owns the rows).
pub fn render_agents(_app: &App) -> String {
    // T2 formats its rows through `clean`, like the footer does.
    words::AGENTS_TITLE.to_string()
}

/// The peek pane (T3 owns the text): the title plus the scrolled
/// body, every line through the shared sanitiser. Callers pass the
/// pane width so a narrow terminal never wraps the pane; the full
/// Home render in T2 lays these lines out. The snapshot rides along
/// for the title's status word and model.
pub fn render_peek(app: &App, width: usize) -> String {
    crate::peek::render(&app.peek, app.snapshot.as_ref(), width).join("\n")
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

    /// The peek pane alone at the three spec widths (80, 120 and
    /// the 60-column full-screen fallback), in unicode and ASCII: the
    /// committed screens for this ticket. The Home-composed screens
    /// land with T2's layout in a follow-up after both tickets merge.
    /// The pane carries no glyphs, so the ASCII screens match the
    /// unicode bytes; the ascii-clean test below keeps that promise
    /// pinned between reblesses.
    fn peek_screen_app() -> App {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            agents: Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                model: Some("model-x".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        });
        app.selected = Some("agent-a9".to_string());
        app.peek.shown = Some(crate::peek::PeekTarget {
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                PeekLine {
                    at: "19:40:00".to_string(),
                    text: "curve summary written".to_string(),
                },
                PeekLine {
                    at: "19:40:01".to_string(),
                    text: "review pass started".to_string(),
                },
                PeekLine {
                    at: "19:40:02".to_string(),
                    text: "waiting on the checks".to_string(),
                },
            ],
            truncated: true,
        });
        app
    }

    fn render_peek_screen(terminal: &mut Terminal<TestBackend>, app: &App) {
        let text = render_peek(app, terminal.backend().buffer().area.width as usize);
        terminal
            .draw(|frame| {
                frame.render_widget(
                    Paragraph::new(text.as_str()).wrap(Wrap { trim: false }),
                    frame.area(),
                );
            })
            .unwrap();
    }

    #[test]
    fn peek_screen_at_80_columns() {
        let mut terminal = backend(80, 24);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-80x24.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_120_columns() {
        let mut terminal = backend(120, 40);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-120x40.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_60_columns_fullscreen() {
        let mut terminal = backend(60, 20);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-60x20.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_80_columns_ascii() {
        let mut terminal = backend(80, 24);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-80x24-ascii.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_120_columns_ascii() {
        let mut terminal = backend(120, 40);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-120x40-ascii.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_60_columns_fullscreen_ascii() {
        let mut terminal = backend(60, 20);
        render_peek_screen(&mut terminal, &peek_screen_app());
        check_snapshot("peek-60x20-ascii.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screens_stay_ascii_clean() {
        // The peek pane prints words only, no glyphs: the unicode
        // render at every spec width is already ASCII, which is why
        // the ASCII screens above match the unicode bytes. This guard
        // keeps that promise pinned, so a rebless can never commit a
        // non-ASCII "ASCII" screen.
        for (width, height) in [(80, 24), (120, 40), (60, 20)] {
            let mut terminal = backend(width, height);
            render_peek_screen(&mut terminal, &peek_screen_app());
            let out = rendered(&terminal);
            assert!(
                out.is_ascii(),
                "the peek screen stays ASCII at {width}x{height}, got {out:?}"
            );
        }
    }

    /// T1 pins these skeleton shapes: the 80x24 home, the 40x12
    /// boundary, and the too-small screen. The full matrix at
    /// 80x24, 120x40, 60x20 and 40x12 (unicode, ASCII, `NO_COLOR`)
    /// is T5's, landing with the panes it snapshots.
    #[test]
    fn the_peek_pane_renders_its_title_and_text() {
        use crate::model::{PeekDoc, PeekLine};
        use crate::peek::PeekTarget;
        let mut app = App::default();
        app.peek.shown = Some(PeekTarget {
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "19:40:02".to_string(),
                text: "curve summary written".to_string(),
            }],
            truncated: false,
        });
        let text = render_peek(&app, 80);
        assert!(
            text.contains("Peek: repo-a#41 worker (following)"),
            "the pane names its target and follow word, got {text:?}"
        );
        assert!(
            text.contains("19:40:02 curve summary written"),
            "the pane shows the fetched text, got {text:?}"
        );
        let empty = render_peek(&App::default(), 60);
        assert_eq!(empty, "Peek: no ticket, no peek");
    }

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
}
