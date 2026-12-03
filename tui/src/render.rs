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

use ratatui::backend::{Backend, TestBackend};
use ratatui::layout::{Constraint, Direction, Layout};
use ratatui::style::{Modifier, Style};
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::Terminal;

use crate::app::{App, Footer};
use crate::layout::{breakpoint, Breakpoint, Pane};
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
            let block = crate::home::home_needs_block(&app.home, doc, now, false, false);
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

/// The peek pane (T3 owns the text): the title plus the scrolled
/// body, every line through the shared sanitiser. Callers pass the
/// pane width so a narrow terminal never wraps the pane, and the
/// glyph set for the cut marker; the Home and agent draws lay these
/// lines out. The snapshot rides along for the title's status word
/// and model.
pub fn render_peek(app: &App, width: usize, ascii: bool) -> String {
    crate::peek::render(&app.peek, app.snapshot.as_ref(), width, ascii).join("\n")
}

/// The peek lines for one frame: the pane text split into rows, or
/// nothing while the pane is closed. The frame windows them to the
/// rows left under the lists.
fn peek_lines(app: &App, width: usize, ascii: bool) -> Vec<String> {
    if !app.peek.open {
        return Vec::new();
    }
    render_peek(app, width, ascii)
        .lines()
        .map(str::to_string)
        .collect()
}

/// Stub: the footer (T4 owns the chips and sentences).
pub fn render_footer(app: &App) -> String {
    footer_line(app)
}

/// The cut marker for a truncated line: the shared ellipsis
/// (`~` in ASCII), so a cut line never passes as whole.
pub fn truncation_mark(ascii: bool) -> char {
    if ascii {
        '~'
    } else {
        '\u{2026}'
    }
}

/// Truncate a line to a column width, marking the cut with the shared
/// marker. Widths count display columns, not characters: wide text is
/// cut by what the terminal shows, so two CJK columns count two.
pub fn truncate_line(line: &str, width: u16, ascii: bool) -> String {
    use unicode_width::{UnicodeWidthChar, UnicodeWidthStr};
    if width == 0 {
        return String::new();
    }
    if UnicodeWidthStr::width(line) <= width as usize {
        return line.to_string();
    }
    let mark = truncation_mark(ascii);
    let mut out = String::new();
    let mut taken = 0usize;
    for ch in line.chars() {
        let char_width = UnicodeWidthChar::width(ch).unwrap_or(0);
        if taken + char_width > width as usize - 1 {
            break;
        }
        out.push(ch);
        taken += char_width;
    }
    out.push(mark);
    out
}

/// One loop iteration: fold the event through the pure transition,
/// then redraw through the real draw path. The main loop calls this
/// for every event, and the test below drives the same function
/// with a fake backend, so a deleted draw call would fail the test
/// instead of blanking the terminal.
pub fn step<B: Backend>(
    app: &mut App,
    event: crate::app::Event,
    terminal: &mut Terminal<B>,
    ascii: bool,
) -> Vec<crate::app::Effect> {
    let pending = crate::app::update(app, event);
    let _ = draw_home(terminal, app, ascii);
    pending
}

/// Draw the full-screen agent view: the agent's header (ticket,
/// role, server status word, model, stage) and the peek at full
/// size, with the agent hint bar pinned to the bottom row.
fn draw_agent(frame: &mut ratatui::Frame<'_>, app: &App, ascii: bool, width: u16, height: u16) {
    let buffer = frame.buffer_mut();
    let bold = Style::default().add_modifier(Modifier::BOLD);
    let plain = Style::default();
    let mut put = |x: u16, y: u16, line: &str, max: u16, style: Style| {
        if y >= height {
            return;
        }
        buffer.set_string(x, y, truncate_line(line, max, ascii), style);
    };
    let mut y = 0u16;
    for (index, line) in crate::peek::agent_header(app.snapshot.as_ref(), app.selected.as_deref())
        .iter()
        .enumerate()
    {
        if y + 1 >= height {
            break;
        }
        put(0, y, line, width, if index == 0 { bold } else { plain });
        y += 1;
    }
    // The peek at full size: title plus the scrolled body windowed
    // to the rows left. The rows already count columns, so the cell
    // writer keeps them verbatim.
    let body_h = (height as usize).saturating_sub(y as usize + 1);
    let peek = render_peek(app, width as usize, ascii);
    for line in peek.lines().take(body_h) {
        if y + 1 >= height {
            break;
        }
        put(0, y, line, width, plain);
        y += 1;
    }
    if height > 0 {
        put(
            0,
            height - 1,
            &crate::keys::hint_text_agent(width),
            width,
            plain,
        );
    }
}

/// Draw Home (and the agent view): the one real draw path. The main
/// loop calls this after every event (snapshot answers, resizes,
/// ticks), and the snapshot screens exercise the same function, so
/// the pinned buffers show what the terminal shows. The header rows
/// and the hint bar stay fixed while a pane scrolls under its cursor;
/// when content overflows, the hint bar pins to the bottom row.
/// Focused pane titles draw bold beside their heavy rule, so focus is
/// never colour alone. `Enter` on a Running now row switches to the
/// agent view (which reads `app.screen` here); the peek pane draws
/// under the lists while open.
pub fn draw_home<B: Backend>(
    terminal: &mut Terminal<B>,
    app: &App,
    ascii: bool,
) -> std::io::Result<()> {
    terminal.draw(|frame| {
        let area = frame.area();
        let (width, height) = (area.width, area.height);
        if breakpoint(width, height) == Breakpoint::TooSmall {
            frame.render_widget(
                Paragraph::new(words::too_small_line(width, height).as_str())
                    .wrap(Wrap { trim: false }),
                area,
            );
            return;
        }
        if app.screen == crate::app::Screen::Agent {
            draw_agent(frame, app, ascii, width, height);
            return;
        }
        let snapshot = app.snapshot.as_ref();
        let selected = app.selected.as_deref();
        let age_s = app.footer_age().unwrap_or(0);
        let peek = peek_lines(app, width as usize, ascii);
        let fr = crate::home::home_frame(
            &app.home, snapshot, selected, age_s, width, height, ascii, &peek,
        );
        let buffer = frame.buffer_mut();
        let bold = Style::default().add_modifier(Modifier::BOLD);
        let plain = Style::default();
        // One cell writer: truncate to the remaining width with the
        // cut marker, never writing past the area.
        let mut put = |x: u16, y: u16, line: &str, max: u16, style: Style| {
            if y >= height {
                return;
            }
            buffer.set_string(x, y, truncate_line(line, max, ascii), style);
        };
        let mut y = 0u16;
        // Reserve the bottom row for the hint bar.
        for line in &fr.header {
            if y + 1 >= height {
                break;
            }
            put(0, y, line, width, plain);
            y += 1;
        }
        if fr.side_by_side {
            let left = fr.needs_block();
            let right = fr.agents_block();
            let rows = left.len().max(right.len());
            let right_x = (fr.left_width as u16) + 1;
            let right_w = width.saturating_sub(right_x);
            for index in 0..rows {
                if y + 1 >= height {
                    break;
                }
                let l = left.get(index).map(String::as_str).unwrap_or("");
                let r = right.get(index).map(String::as_str).unwrap_or("");
                let ls = if index == 0 && fr.focus == Pane::NeedsYou {
                    bold
                } else {
                    plain
                };
                let rs = if index == 0 && fr.focus == Pane::Agents {
                    bold
                } else {
                    plain
                };
                put(0, y, l, fr.left_width as u16, ls);
                put(right_x, y, r, right_w, rs);
                y += 1;
            }
        } else {
            for (block, pane) in [
                (fr.needs_block(), Pane::NeedsYou),
                (fr.agents_block(), Pane::Agents),
            ] {
                if block.is_empty() || (block.len() == 1 && block[0].is_empty()) {
                    continue;
                }
                for (index, line) in block.iter().enumerate() {
                    if y + 1 >= height {
                        break;
                    }
                    let style = if index == 0 && fr.focus == pane {
                        bold
                    } else {
                        plain
                    };
                    put(0, y, line, width, style);
                    y += 1;
                }
            }
        }
        // The open peek pane under the lists, with the same
        // bold-title heavy-rule focus marking as the list panes.
        let peeked = fr.peek_block();
        if !(peeked.is_empty() || (peeked.len() == 1 && peeked[0].is_empty())) {
            for (index, line) in peeked.iter().enumerate() {
                if y + 1 >= height {
                    break;
                }
                let style = if index == 0 && fr.focus == Pane::Peek {
                    bold
                } else {
                    plain
                };
                put(0, y, line, width, style);
                y += 1;
            }
        }
        if height > 0 {
            put(0, height - 1, &fr.hint, width, plain);
        }
    })?;
    Ok(())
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

    #[test]
    fn a_cut_line_is_marked_never_silent() {
        assert_eq!(truncate_line("abcdef", 10, false), "abcdef");
        assert_eq!(truncate_line("abcdef", 6, false), "abcdef");
        assert_eq!(truncate_line("abcdef", 5, false), "abcd\u{2026}");
        assert_eq!(truncate_line("abcdef", 5, true), "abcd~");
        assert_eq!(truncate_line("abcdef", 1, false), "\u{2026}");
        assert_eq!(truncate_line("abcdef", 0, false), "");
    }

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

    fn render_peek_screen(terminal: &mut Terminal<TestBackend>, app: &App, ascii: bool) {
        let text = render_peek(app, terminal.backend().buffer().area.width as usize, ascii);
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
        render_peek_screen(&mut terminal, &peek_screen_app(), false);
        check_snapshot("peek-80x24.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_120_columns() {
        let mut terminal = backend(120, 40);
        render_peek_screen(&mut terminal, &peek_screen_app(), false);
        check_snapshot("peek-120x40.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_60_columns_fullscreen() {
        let mut terminal = backend(60, 20);
        render_peek_screen(&mut terminal, &peek_screen_app(), false);
        check_snapshot("peek-60x20.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_80_columns_ascii() {
        let mut terminal = backend(80, 24);
        render_peek_screen(&mut terminal, &peek_screen_app(), true);
        check_snapshot("peek-80x24-ascii.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_120_columns_ascii() {
        let mut terminal = backend(120, 40);
        render_peek_screen(&mut terminal, &peek_screen_app(), true);
        check_snapshot("peek-120x40-ascii.txt", &rendered(&terminal));
    }

    #[test]
    fn peek_screen_at_60_columns_fullscreen_ascii() {
        let mut terminal = backend(60, 20);
        render_peek_screen(&mut terminal, &peek_screen_app(), true);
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
            render_peek_screen(&mut terminal, &peek_screen_app(), true);
            let out = rendered(&terminal);
            assert!(
                out.is_ascii(),
                "the peek screen stays ASCII at {width}x{height}, got {out:?}"
            );
        }
    }

    /// T1 pins these skeleton shapes: the 80x24 home, the 40x12
    /// boundary, and the too-small screen. The full Home matrix
    /// lives under `tests/screens/`, pinned by the test below.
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
        let text = render_peek(&app, 80, false);
        assert!(
            text.contains("Peek: repo-a#41 worker (following)"),
            "the pane names its target and follow word, got {text:?}"
        );
        assert!(
            text.contains("19:40:02 curve summary written"),
            "the pane shows the fetched text, got {text:?}"
        );
        let empty = render_peek(&App::default(), 60, false);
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

    /// One Home screen through the real draw path: the fixture
    /// app (a live read, 3 s old) at a size and glyph set. Ended
    /// rows unfold so every status word the fixture sends reaches a
    /// cell; each visible cell asserts its glyph beside its word,
    /// never a style alone. The buffer is the same `draw_home` the
    /// main loop calls, so the pinned screens show what the
    /// terminal shows. `NO_COLOR` drops colour only, so its screens
    /// carry the same symbols as unicode by construction; the
    /// nocolor run asserts the same cells plus the absence of
    /// escape bytes, pinning that words and glyphs carry the
    /// meaning without colour.
    fn home_screen(width: u16, height: u16, ascii: bool, nocolor: bool, name: &str) {
        use crate::home::HomeState;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        // Needs-you focus keeps every advertised key live: Enter
        // jumps from Needs you and opens the agent view on Running
        // now, so each bar names its own Enter.
        app.home = HomeState {
            fold_ended: false,
            focus: crate::layout::Pane::NeedsYou,
            ..HomeState::default()
        };
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The drawn portion mirrors the draw: the framed lines cut
        // at the width with the cut marker, the hint bar pinned to
        // the bottom row when content overflows.
        let lines = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            3,
            width,
            height,
            ascii,
            &[],
        );
        let mut shown: Vec<String> = lines
            .iter()
            .take(height as usize)
            .map(|line| truncate_line(line, width, ascii))
            .collect();
        if lines.len() > height as usize {
            shown[height as usize - 1] = truncate_line(lines.last().unwrap(), width, ascii);
        }
        let shown = shown.join("\n");
        let text = lines.join("\n");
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
        if nocolor {
            assert!(
                !out.contains('\u{1b}'),
                "{name}: no colour codes reach a nocolor screen, got {out:?}"
            );
        }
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
            let head = truncate_line(marker, width, ascii);
            if shown.contains(&head) {
                assert!(
                    out.contains(&head),
                    "{name}: the buffer keeps {head:?}, got {out:?}"
                );
            }
        }
        assert!(
            lines.last().is_some_and(|hint| hint.contains("Tab")
                && hint.contains("Enter")
                && hint.contains('?')),
            "{name}: the hint bar stays fixed on the bottom row, got {lines:?}"
        );
        check_screen(name, &out);
    }

    /// The T2 Home matrix: 80x24, 120x40, 60x20 and 40x12, each
    /// in unicode, ASCII and `NO_COLOR`. The text buffer carries
    /// no colour, so each nocolor screen matches its unicode twin
    /// by construction; the nocolor run asserts the same cells plus
    /// the absence of escape bytes instead.
    #[test]
    fn home_screens_pin_the_matrix() {
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20), (40, 12)] {
            home_screen(
                width,
                height,
                false,
                false,
                &format!("home-{width}x{height}-unicode.txt"),
            );
            home_screen(
                width,
                height,
                true,
                false,
                &format!("home-{width}x{height}-ascii.txt"),
            );
            home_screen(
                width,
                height,
                false,
                true,
                &format!("home-{width}x{height}-nocolor.txt"),
            );
        }
    }

    /// The default folded screen: `fold_ended` holds (as shipped),
    /// so the ended rows read as the one folded line.
    #[test]
    fn home_folded_screen_pins_the_ended_line() {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        let text = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            3,
            80,
            24,
            false,
            &[],
        )
        .join("\n");
        assert!(
            text.contains("1 ended"),
            "the folded ended rows read as one line, got {text:?}"
        );
        assert!(
            out.contains("1 ended"),
            "the buffer keeps the folded line, got {out:?}"
        );
        check_screen("home-80x24-folded-unicode.txt", &out);
    }

    /// One Home screen with the peek pane open through the real draw
    /// path: the fixture app with a ticketed selection, the pane open
    /// and focused (the live polling state), and a ready answer with
    /// the truncation marker. The follow state reads in words, never
    /// colour: the title names it, and each status cell still pairs
    /// its glyph with its word.
    fn home_peek_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::home::HomeState;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        app.peek.open = true;
        app.home = HomeState {
            focus: crate::layout::Pane::Peek,
            ..HomeState::default()
        };
        app.peek.shown = Some(crate::peek::PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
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
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The lists size first: their markers and the peek title hold
        // at every width. The peek body shows where the lists leave
        // rows for it (80x24 and 120x40); at 60x20 the lists fill the
        // body and the title carries the pane alone.
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s old",
            "Peek: repo-b#7 worker running m1 (following)",
        ] {
            let head = truncate_line(marker, width, ascii);
            assert!(
                out.contains(&head),
                "{name}: the buffer keeps {head:?}, got {out:?}"
            );
        }
        if width >= 80 {
            for marker in [
                "19:40:00 curve summary written",
                "Older lines are in the session file.",
            ] {
                let head = truncate_line(marker, width, ascii);
                assert!(
                    out.contains(&head),
                    "{name}: the buffer keeps {head:?}, got {out:?}"
                );
            }
            // The open pane takes what is left: Needs you and Running
            // now keep their rows beside and above it.
            for marker in ["Needs you", "Running now"] {
                assert!(
                    out.contains(marker),
                    "{name}: the lists keep their rows, got {out:?}"
                );
            }
        }
        assert!(
            out.contains("Tab") && out.contains('?'),
            "{name}: the hint bar stays fixed on the bottom row, got {out:?}"
        );
        check_screen(name, &out);
    }

    /// One Home screen with a long peek tail through the real draw
    /// path: a 40-line answer at 80x24. The lists size first, so
    /// Needs you and Running now keep every row and the peek takes
    /// only what is left.
    fn home_peek_long_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::home::HomeState;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        app.peek.open = true;
        app.home = HomeState {
            focus: crate::layout::Pane::Peek,
            ..HomeState::default()
        };
        app.peek.shown = Some(crate::peek::PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..40)
                .map(|n| PeekLine {
                    at: format!("19:40:{n:02}"),
                    text: format!("tail line {n}"),
                })
                .collect(),
            truncated: true,
        });
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        for marker in ["Needs you", "Running now", "Peek: repo-b#7"] {
            assert!(
                out.contains(marker),
                "{name}: the lists keep their rows beside the long peek, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    #[test]
    fn home_peek_long_screen_pins_the_lists_first_order() {
        home_peek_long_screen(80, 24, false, "home-peek-long-80x24-unicode.txt");
        home_peek_long_screen(80, 24, true, "home-peek-long-80x24-ascii.txt");
        home_peek_long_screen(120, 40, false, "home-peek-long-120x40-unicode.txt");
        home_peek_long_screen(120, 40, true, "home-peek-long-120x40-ascii.txt");
    }

    /// The T3 Home matrix with the peek pane open: the three spec
    /// widths in unicode and ASCII. The Home-composed screens after
    /// both tickets merge land with the follow-up; these pin the
    /// pane open at every width first.
    #[test]
    fn home_peek_screens_pin_the_open_pane() {
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20)] {
            home_peek_screen(
                width,
                height,
                false,
                &format!("home-peek-{width}x{height}-unicode.txt"),
            );
            home_peek_screen(
                width,
                height,
                true,
                &format!("home-peek-{width}x{height}-ascii.txt"),
            );
        }
    }

    /// One full-screen agent view through the real draw path: the
    /// fixture app on the selected agent, with the pane open and a
    /// ready answer. The header names the ticket, the role, the
    /// server's status word, the model and the stage; the peek below
    /// reads at full size.
    fn agent_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::app::Screen;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        app.screen = Screen::Agent;
        app.peek.open = true;
        app.peek.shown = Some(crate::peek::PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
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
            ],
            truncated: false,
        });
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        for marker in [
            "Agent repo-b#7 worker",
            "running, model m1, stage Working, round 1",
            "Peek: repo-b#7 worker running m1 (following)",
            "19:40:00 curve summary written",
        ] {
            let head = truncate_line(marker, width, ascii);
            assert!(
                out.contains(&head),
                "{name}: the buffer keeps {head:?}, got {out:?}"
            );
        }
        assert!(
            out.contains("q back") || out.contains("q Esc"),
            "{name}: the agent bar names the way back, got {out:?}"
        );
        check_screen(name, &out);
    }

    #[test]
    fn agent_screens_pin_the_header_and_full_size_peek() {
        agent_screen(80, 24, false, "agent-80x24-unicode.txt");
        agent_screen(80, 24, true, "agent-80x24-ascii.txt");
    }

    #[test]
    fn home_too_small_names_the_real_size() {
        use crate::home::HomeState;
        let doc = fixture_snapshot();
        let lines = crate::home::home_lines(
            &HomeState::default(),
            Some(&doc),
            None,
            0,
            39,
            12,
            false,
            &[],
        );
        assert_eq!(
            lines,
            vec!["terminal too small: needs 40x12, has 39x12".to_string()]
        );
        let mut app = App::default();
        app.snapshot = Some(doc);
        let mut terminal = backend(39, 12);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.replace('\n', " ")
                .contains("terminal too small: needs 40x12, has 39x12"),
            "too-small wraps but names the real size, got {out:?}"
        );
        check_screen("too-small-39x12.txt", &out);
    }

    #[test]
    fn the_loop_step_draws_a_frame_after_a_snapshot_a_resize_and_a_tick() {
        // The main loop calls `step` for every event, and this test
        // drives that same function with a fake backend: a snapshot
        // arrival, a resize and a tick each leave a fresh frame in
        // the buffer, so a deleted draw call fails here instead of
        // blanking the terminal.
        use crate::app::Event;
        use crate::client::SnapshotFetch;
        let mut app = App::default();
        app.home.focus = crate::layout::Pane::Agents;
        let mut terminal = backend(80, 24);
        step(
            &mut app,
            Event::Tick { now_epoch_s: 0 },
            &mut terminal,
            false,
        );
        assert!(
            rendered(&terminal).contains("no snapshot yet"),
            "before the first read the screen says so"
        );
        let doc = fixture_snapshot();
        let now = doc.fleet_header.as_ref().and_then(|h| h.now).unwrap_or(0.0);
        let effects = step(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(doc),
                etag: None,
            })),
            &mut terminal,
            false,
        );
        assert!(effects.is_empty());
        let out = rendered(&terminal);
        assert!(
            out.contains("7 things need you (2 running, 1 waiting, 1 held)."),
            "a snapshot arrival redraws the verdict, got {out:?}"
        );
        terminal.backend_mut().resize(120, 40);
        step(
            &mut app,
            Event::Resize {
                width: 120,
                height: 40,
            },
            &mut terminal,
            false,
        );
        assert!(
            rendered(&terminal).contains("Running now"),
            "a resize redraws at the new size"
        );
        step(
            &mut app,
            Event::Tick {
                now_epoch_s: now as u64 + 10,
            },
            &mut terminal,
            false,
        );
        let out = rendered(&terminal);
        assert!(
            out.contains("10 s old"),
            "a tick redraws the as-of age, got {out:?}"
        );
    }

    #[test]
    fn tab_or_p_to_peek_makes_the_request_and_closing_stops_it() {
        // Tab or `p` to Peek makes the peek request go out, and
        // closing it stops it: the main loop drives `step` for every
        // keypress, the mirrored ask follows, and the worker polls
        // only while the pane is on screen (zero calls closed).
        use crate::app::Event;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok { age_s: 3 });
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(80, 24);
        assert_eq!(
            crate::peek::ask_for(&app),
            None,
            "closed: the worker makes zero calls"
        );
        let effects = step(
            &mut app,
            Event::Key {
                key: "p".to_string(),
            },
            &mut terminal,
            false,
        );
        assert!(effects.is_empty(), "opening parks no fetch itself");
        assert!(app.peek.open, "`p` opens the pane");
        assert_eq!(app.home.focus, crate::layout::Pane::Peek);
        let want = crate::peek::PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        };
        assert_eq!(
            crate::peek::ask_for(&app),
            Some(want.clone()),
            "the worker's next tick fetches the ticketed selection"
        );
        // The worker's answer folds back through the same `step`,
        // and the buffer shows the pane under the lists.
        step(
            &mut app,
            Event::PeekFetched {
                target: want,
                result: Ok(PeekDoc {
                    state: "ready".to_string(),
                    lines: vec![PeekLine {
                        at: "19:40:00".to_string(),
                        text: "curve summary written".to_string(),
                    }],
                    truncated: false,
                }),
            },
            &mut terminal,
            false,
        );
        let out = rendered(&terminal);
        assert!(
            out.contains("Peek: repo-b#7 worker running m1 (following)"),
            "the buffer shows the live pane, got {out:?}"
        );
        assert!(
            out.contains("19:40:00 curve summary written"),
            "the fetched text reaches the screen, got {out:?}"
        );
        assert!(
            out.contains("Running now"),
            "the lists keep their rows above the pane, got {out:?}"
        );
        // Closing stops the poll: the ask goes quiet and the pane
        // leaves the screen.
        step(
            &mut app,
            Event::Key {
                key: "p".to_string(),
            },
            &mut terminal,
            false,
        );
        assert!(!app.peek.open, "a second `p` closes the pane");
        assert_eq!(
            crate::peek::ask_for(&app),
            None,
            "closed: the worker makes zero calls again"
        );
        let out = rendered(&terminal);
        assert!(
            !out.contains("Peek: repo-b#7"),
            "the closed pane leaves the screen, got {out:?}"
        );
    }
}
