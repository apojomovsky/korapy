//! Rendering: pure functions over `&App`, `&Theme`, `&Glyphs`.
//!
//! T1 owns the layout mapping plus stub renderers for header,
//! needs-you, agents, peek and footer. The only live screen is the
//! one-line as-of footer proving a real read; the full Home panes
//! land in T2. The section 6 snapshot matrix (80x24, 120x40, 60x20
//! and 40x12, in unicode, ASCII and `NO_COLOR`) lands in T5 with the
//! full panes; T1 pins only the 80x24 skeleton shape below, with a
//! bless switch.

use ratatui::backend::TestBackend;
use ratatui::layout::{Constraint, Direction, Layout};
use ratatui::widgets::Paragraph;
use ratatui::Terminal;

use crate::app::App;
use crate::theme::Theme;
use crate::words;

/// The one-line as-of footer proving a real read: the host, then
/// `data as of HH:MM:SS, N s old` from the snapshot's own `now`,
/// ticked by the 1 Hz ticker between polls.
pub fn footer_line(app: &App, age_s: u64) -> String {
    match &app.snapshot {
        Some(doc) => match &doc.fleet_header {
            Some(header) => {
                let host = header.host.as_deref().unwrap_or(words::UNKNOWN_HOST);
                let when = header
                    .now_iso
                    .as_deref()
                    .and_then(|iso| iso.split('T').nth(1))
                    .and_then(|time| time.split('.').next())
                    .unwrap_or("--");
                format!("{host}  {}{when}, {age_s} s old", words::DATA_AS_OF)
            }
            None => format!("{}  {}--", words::UNKNOWN_HOST, words::DATA_AS_OF),
        },
        None => words::NO_SNAPSHOT_YET.to_string(),
    }
}

/// Stub: the header area renders the host and freshness.
pub fn render_header(app: &App, _theme: Theme) -> String {
    footer_line(app, 0)
}

/// Stub: the Needs-you pane (T2 owns the rows).
pub fn render_needs_you(_app: &App) -> String {
    words::NEEDS_YOU_TITLE.to_string()
}

/// Stub: the Running-now pane (T2 owns the rows).
pub fn render_agents(_app: &App) -> String {
    words::AGENTS_TITLE.to_string()
}

/// Stub: the peek pane (T3 owns the text).
pub fn render_peek(_app: &App) -> String {
    words::PEEK_TITLE.to_string()
}

/// Stub: the footer (T4 owns the chips and sentences).
pub fn render_footer(app: &App) -> String {
    footer_line(app, 0)
}

/// Render the skeleton screen into a test backend: header stub,
/// footer line, and the hint bar, so snapshot tests pin the shape.
pub fn render_skeleton(
    terminal: &mut Terminal<TestBackend>,
    app: &App,
    theme: Theme,
) -> std::io::Result<()> {
    let _ = theme;
    let line = footer_line(app, 0);
    terminal.draw(|frame| {
        let areas = Layout::default()
            .direction(Direction::Vertical)
            .constraints([Constraint::Min(1), Constraint::Length(1)])
            .split(frame.area());
        frame.render_widget(Paragraph::new("korapy-tui skeleton"), areas[0]);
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

    #[test]
    fn the_footer_proves_a_real_read() {
        use crate::model::FleetHeader;
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now_iso: Some("2026-11-07T19:42:16.649675-03:00".to_string()),
                ..Default::default()
            }),
            ..Default::default()
        });
        let line = footer_line(&app, 3);
        assert!(line.contains("host-1"), "footer names the host");
        assert!(
            line.contains("data as of 19:42:16, 3 s old"),
            "footer names the as-of read and its age, got {line:?}"
        );
    }

    /// T1 pins only this one skeleton shape: the full matrix at
    /// 80x24, 120x40, 60x20 and 40x12 (unicode, ASCII, `NO_COLOR`)
    /// is T5's, landing with the panes it snapshots.
    #[test]
    fn skeleton_renders_at_80x24() {
        let mut terminal = backend(80, 24);
        let mut app = App::default();
        app.snapshot = Some(Snapshot::default());
        render_skeleton(&mut terminal, &app, Theme::Dark).unwrap();
        let buffer = terminal.backend().buffer().clone();
        let mut out = String::new();
        for y in 0..24 {
            let mut row = String::new();
            for x in 0..80 {
                let symbol = buffer[(x, y)].symbol();
                row.push(symbol.chars().next().unwrap_or(' '));
            }
            out.push_str(row.trim_end());
            out.push('\n');
        }
        check_snapshot("skeleton-80x24.txt", &out);
    }
}
