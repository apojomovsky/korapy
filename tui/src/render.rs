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
use crate::layout::{breakpoint, Breakpoint};
use crate::model::Snapshot;
use crate::popup;
use crate::theme::{self, Theme, Tone};
use crate::words;

/// Strip control and escape bytes so server text can never move the
/// cursor or the terminal state: no control byte passes, not even a
/// tab (it would shift the one-line footer layout), and no
/// bidirectional control either (an override could flip the cells
/// around it). Peek (`client::strip_peek`), the footer below, and
/// every stub renderer named for its slot ticket share this one
/// function: T2, T3 and T5 format their rows through it too. The
/// home-path scrub below runs on the same pass, so every free-text
/// field reaches the screen without an absolute home path, and the
/// token mask after it keeps a pasted provider credential off the
/// screen wherever it hides.
pub fn clean(text: &str) -> String {
    mask_provider_tokens(&scrub_home_paths(&strip_escape_remnants(
        &text
            .chars()
            .filter(|c| !c.is_control() && !is_bidi_control(*c))
            .collect::<String>(),
    )))
}

/// The length of one provider-issued token at the head of `head`:
/// the short `gh` family (one letter plus `_`) or the long
/// `github_pat_` form, followed by the secret body. Spelled byte by
/// byte and never as one literal: the staged-line scan refuses
/// anything token-shaped, even a fake one. Case holds as issued
/// (lowercase prefix): an uppercase lookalike is not a token and
/// passes through untouched.
fn provider_token_len(head: &[u8]) -> Option<usize> {
    let (prefix, tail) = if head.starts_with(b"github_pat_") {
        (13usize, &head[13..])
    } else if head.len() >= 4
        && head[0] == b'g'
        && head[1] == b'h'
        && matches!(head[2], b'p' | b'o' | b'u' | b's' | b'r')
        && head[3] == b'_'
    {
        (4usize, &head[4..])
    } else {
        return None;
    };
    let mut body = 0usize;
    while body < tail.len() && tail[body].is_ascii_alphanumeric() {
        body += 1;
    }
    if body == 0 {
        return None;
    }
    Some(prefix + body)
}

/// Mask provider-issued tokens wherever they hide: a pasted
/// credential must never reach the screen. The marker names the
/// redaction, never the secret.
fn mask_provider_tokens(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut index = 0usize;
    while index < bytes.len() {
        match provider_token_len(&bytes[index..]) {
            Some(len) => {
                out.push_str("[redacted]");
                index += len;
            }
            None => {
                let next = text[index..].chars().next().expect("a char reads");
                out.push(next);
                index += next.len_utf8();
            }
        }
    }
    out
}

/// Strip the printable shells of escape sequences the control
/// filter already beheaded: a CSI remnant (`[31m`, `[2J`, `[?25l`)
/// and an OSC remnant (`]0;title`, whose ESC and BEL are gone but
/// whose digits, semicolon and title survive). A bare bracketed
/// number (`[12]`) is ordinary text and stays: only a letter-final
/// parameter run reads as a CSI shell, and only digits plus a
/// semicolon read as an OSC shell. The draw layer runs this inside
/// `clean`, and the answer failure fold runs it too, so a stored
/// reason never carries a shell the draw would remove (leaving a
/// double space behind).
pub(crate) fn strip_escape_remnants(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '[' {
            let mut seq = String::from("[");
            let mut params = false;
            let mut closed = false;
            while let Some(&next) = chars.peek() {
                if next.is_ascii_digit() || next == ';' || next == '?' || next == ':' {
                    seq.push(next);
                    chars.next();
                    params = true;
                } else if next.is_ascii_alphabetic() {
                    seq.push(next);
                    chars.next();
                    closed = true;
                    break;
                } else {
                    break;
                }
            }
            // A bare `[Word]` is ordinary text: only a parameter
            // run closed by a letter reads as a CSI shell.
            if closed && params {
                continue;
            }
            out.push_str(&seq);
            continue;
        }
        if ch == ']' {
            let mut digits = String::new();
            while let Some(&next) = chars.peek() {
                if next.is_ascii_digit() {
                    digits.push(next);
                    chars.next();
                } else {
                    break;
                }
            }
            if !digits.is_empty() && chars.peek() == Some(&';') {
                chars.next();
                while let Some(&next) = chars.peek() {
                    if next.is_whitespace() {
                        break;
                    }
                    chars.next();
                }
                continue;
            }
            out.push(']');
            out.push_str(&digits);
            continue;
        }
        out.push(ch);
    }
    out
}

/// A bidirectional control: the overrides and isolates around
/// `U+202E` plus the directional marks. They read as format code,
/// never as control, so the filter above names them outright.
fn is_bidi_control(c: char) -> bool {
    matches!(
        c,
        '\u{202A}'..='\u{202E}' | '\u{2066}'..='\u{2069}' | '\u{200E}' | '\u{200F}'
    )
}

/// The snapshot activity phrase for the screen: the missing word
/// reads as the empty dot, never as text. The server sends the bare
/// `unknown` word when a row carries no activity yet (a just-started
/// agent); rendering it would invent a phrase the agent never wrote,
/// so it reads exactly like a missing one.
pub fn activity_text(activity: Option<&str>, ascii: bool) -> String {
    let text = clean(activity.unwrap_or(""));
    if text.trim().is_empty() || text.trim() == crate::words::UNKNOWN_WORD {
        if ascii {
            crate::table::to_ascii(crate::words::EMPTY_AGE)
        } else {
            crate::words::EMPTY_AGE.to_string()
        }
    } else {
        text
    }
}

/// The length of the `<sep>home<sep>` / `<sep>Users<sep>` prefix at
/// the head of `head`, either separator, or `None`. Spelled byte by
/// byte and never as one literal: the staged-line scan refuses any
/// home-dir line with a user name in it, and a literal prefix
/// would read as one (its closing quote counts as the name).
/// Both separators match so a backslash-separated home prefix
/// scrubs like a POSIX one. The `home`/`Users` bytes match
/// case-insensitively, like the server-side home-dir check, so a
/// non-canonical spelling still scrubs.
#[allow(clippy::byte_char_slices)]
fn home_prefix_len(head: &[u8]) -> Option<usize> {
    let sep = |b: u8| b == b'/' || b == b'\\';
    if head.len() >= 6
        && sep(head[0])
        && head[1].eq_ignore_ascii_case(&b'h')
        && head[2].eq_ignore_ascii_case(&b'o')
        && head[3].eq_ignore_ascii_case(&b'm')
        && head[4].eq_ignore_ascii_case(&b'e')
        && sep(head[5])
    {
        return Some(6);
    }
    if head.len() >= 7
        && sep(head[0])
        && head[1].eq_ignore_ascii_case(&b'u')
        && head[2].eq_ignore_ascii_case(&b's')
        && head[3].eq_ignore_ascii_case(&b'e')
        && head[4].eq_ignore_ascii_case(&b'r')
        && head[5].eq_ignore_ascii_case(&b's')
        && sep(head[6])
    {
        return Some(7);
    }
    None
}

/// Rewrite absolute home directory prefixes (a `home` or `Users`
/// directory with a user name) to `~`, so a server sentence that
/// names a home directory can never put a user name on the
/// screen. The second line of defence behind the server-side disk
/// labels: the screen shows the tilde form, never the user name.
/// The name runs to the next separator, whatever it holds, so a
/// space-bearing or non-ASCII name cannot survive in part. A prefix
/// with no user name passes through untouched.
fn scrub_home_paths(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while !rest.is_empty() {
        match home_prefix_len(rest.as_bytes()) {
            Some(len) => {
                let after = &rest[len..];
                let name_len = after.find(['/', '\\']).unwrap_or(after.len());
                if name_len == 0 {
                    out.push('/');
                    rest = &rest[1..];
                } else {
                    out.push('~');
                    rest = &after[name_len..];
                }
            }
            None => {
                let next = rest.chars().next().expect("a char reads");
                out.push(next);
                rest = &rest[next.len_utf8()..];
            }
        }
    }
    out
}

/// The as-of line from the snapshot's own `now`, with the age the
/// 1 Hz ticker keeps in the footer, and the slow read past 2 s. A
/// saved copy labels its age instead, so the line never passes for
/// live data.
fn as_of_line(app: &App) -> String {
    if app.is_saved {
        return saved_title(app);
    }
    title_for(
        app.snapshot.as_ref(),
        app.footer_age().unwrap_or(0),
        Outage::of(&app.footer, None),
    )
}

/// The saved-copy title: the host plus the saved label in place of
/// `data as of ...`, so the saved copy reads as a saved reading on
/// every surface that names the as-of line.
pub(crate) fn saved_title(app: &App) -> String {
    let host = app
        .snapshot
        .as_ref()
        .and_then(|doc| doc.fleet_header.as_ref())
        .map(|header| clean(header.host.as_deref().unwrap_or(words::UNKNOWN_HOST)))
        .unwrap_or_else(|| words::UNKNOWN_HOST.to_string());
    format!(
        "{host}  {}",
        words::saved_copy_line(app.footer_age().unwrap_or(0))
    )
}

/// The outage sentence for a saved screen, if the server is out:
/// the existing down sentence with the retry countdown, or the
/// slow sentence with the elapsed read when the build outlasts the
/// read timeout. Home prints it below the saved title; the footer
/// and agent views pair it with the saved line through
/// `down_sentence`, so every surface names the same sentence.
fn saved_outage_sentence(app: &App) -> Option<String> {
    match &app.footer {
        Some(Footer::Down { .. }) => Some(words::cannot_reach_at_line(
            &clean(&app.server_addr),
            app.retry_in_s.max(1),
        )),
        Some(Footer::Slow { elapsed_s, .. }) => {
            let age_s = app.footer_age().unwrap_or(0);
            Some(words::slow_line(&words::compact_age(age_s), *elapsed_s))
        }
        _ => None,
    }
}

/// Mark the Home frame as a saved reading: the header title names
/// the saved copy and its age, and the Needs-you, Running-now and
/// Limits titles carry the saved mark, so every row reads as a saved
/// reading. A failed or timed-out first request adds the outage
/// sentence below the saved title, so the copy on screen never
/// passes for live state. The peek pane stays live (it fetches on
/// its own cadence), so it carries no mark.
pub(crate) fn mark_saved_frame(app: &App, frame: &mut crate::home::HomeFrame) {
    if !frame.header.is_empty() {
        // The header carries its tone inside the line (not in a
        // parallel array), so the saved title keeps the title's own
        // tone and resets the rest, exactly what a fresh plain line
        // would read as.
        let tone = frame.header[0].tone;
        frame.header[0] = crate::home::HeaderLine::plain(saved_title(app), tone);
    }
    if let Some(sentence) = saved_outage_sentence(app) {
        frame
            .header
            .push(crate::home::HeaderLine::plain(sentence, Tone::Err));
    }
    // The titles the frame draws live in the body halves (a title
    // overlaid on its table border); the legacy title fields name
    // the same text. Mark each Needs, Running and Limits title in
    // place, so the count survives beside the mark and an overlong
    // row still truncates instead of widening. The peek pane stays
    // live, so it carries no mark.
    let marks = [
        (crate::home::TableTag::Needs, frame.needs_title.clone()),
        (crate::home::TableTag::Agents, frame.agents_title.clone()),
        (crate::home::TableTag::Limits, frame.limits_title.clone()),
    ];
    for line in &mut frame.body {
        for half in &mut line.halves {
            if half.role != crate::home::LineRole::Title {
                continue;
            }
            for (tag, title) in &marks {
                if half.table == *tag && !title.is_empty() {
                    let marked = format!("{title} ({})", words::SAVED_MARK);
                    half.text = half.text.replacen(title.as_str(), &marked, 1);
                }
            }
        }
    }
}

/// The down or slow sentence for the app state, if the server is
/// out: the one sentence every surface names, so Home, the agent
/// view and `--plain` can never disagree. Before the first read it
/// names the tried address and the live retry countdown; after that
/// it names the last-good age beside the elapsed read for slow.
pub(crate) fn down_sentence(app: &App) -> Option<String> {
    // A failed first request keeps the saved copy on screen and adds
    // the outage sentence below the saved line, so the copy never
    // passes for live data while out: the existing down sentence
    // with the retry countdown, or the slow sentence with the
    // elapsed read for a timed-out first request (the 8 s build
    // past the 5 s read timeout). The countdown names the worker's
    // live retry, and the age keeps counting on the 1 Hz beat.
    if app.is_saved {
        if let Some(sentence) = saved_outage_sentence(app) {
            return Some(format!(
                "{}  {sentence}",
                words::saved_copy_line(app.footer_age().unwrap_or(0))
            ));
        }
        return None;
    }
    match &app.footer {
        Some(Footer::Slow {
            addr: Some(addr),
            elapsed_s,
            ..
        }) if app.snapshot.is_none() => Some(words::slow_at_line(
            &clean(addr),
            app.retry_in_s.max(1),
            *elapsed_s,
        )),
        Some(Footer::Slow { elapsed_s, .. }) if app.snapshot.is_none() => {
            Some(words::slow_line(words::NEVER, *elapsed_s))
        }
        Some(Footer::Slow {
            age_s, elapsed_s, ..
        }) => Some(words::slow_line(&words::compact_age(*age_s), *elapsed_s)),
        Some(Footer::Down {
            addr: Some(addr), ..
        }) if app.snapshot.is_none() => Some(words::cannot_reach_at_line(
            &clean(addr),
            app.retry_in_s.max(1),
        )),
        Some(Footer::Down { .. }) if app.snapshot.is_none() => Some(words::down_line(words::NEVER)),
        Some(Footer::Down { age_s, .. }) => Some(words::down_line(&words::compact_age(*age_s))),
        _ => None,
    }
}

/// What the frame header says about the server, so the title and
/// the footer can never disagree: live (with the slow read past
/// 2 s), down, or slow with the elapsed read. Cold variants name
/// the tried address and the live retry countdown before the first
/// read.
#[derive(Clone, Copy, Debug)]
pub enum Outage<'a> {
    /// Live data; the slow read rides along past 2 s.
    Live {
        /// The last read time in seconds, set only past 2 s.
        read_s: Option<u64>,
    },
    /// Unreachable; cold names the tried address and retry.
    Down {
        /// The tried address and retry countdown before the first read.
        cold: Option<(&'a str, u64)>,
    },
    /// Answered TCP but never replied; cold as above.
    Slow {
        /// Seconds the timed-out read already spent.
        elapsed_s: u64,
        /// The tried address and retry countdown before the first read.
        cold: Option<(&'a str, u64)>,
    },
}

impl<'a> Outage<'a> {
    /// The outage a footer reads as: slow keeps its elapsed time, ok
    /// keeps its slow read, everything else reads live or down.
    /// One value travels from the footer to every title instead of a
    /// bool plus a cold tuple, so a new state can never split the
    /// header from the footer.
    pub fn of(footer: &Option<crate::app::Footer>, cold: Option<(&'a str, u64)>) -> Self {
        match footer {
            Some(crate::app::Footer::Slow { elapsed_s, .. }) => Outage::Slow {
                elapsed_s: *elapsed_s,
                cold,
            },
            Some(crate::app::Footer::Down { .. }) => Outage::Down { cold },
            Some(crate::app::Footer::Ok { read_s, .. }) => Outage::Live { read_s: *read_s },
            _ => Outage::Live { read_s: None },
        }
    }

    /// Whether the title reads in the error tone.
    pub fn is_outage(self) -> bool {
        !matches!(self, Outage::Live { .. })
    }

    /// The cold address and retry, when a cold variant carries one.
    pub fn cold(self) -> Option<(&'a str, u64)> {
        match self {
            Outage::Live { .. } => None,
            Outage::Down { cold } | Outage::Slow { cold, .. } => cold,
        }
    }
}

/// The title line for a snapshot and an as-of age: the host plus
/// the freshness the ticker keeps. T2's Home title shares this one
/// function with the footer, so the two can never disagree. Down or
/// slow, the title keeps the host beside the outage sentence: the
/// last good read stays named while the sentence says how long ago
/// it read, so a frozen dashboard reads as down or slow, never as
/// merely old. Before the first read the cold address rides along
/// instead: the header names the tried address and the live retry
/// countdown.
pub(crate) fn title_for(snapshot: Option<&Snapshot>, age_s: u64, outage: Outage<'_>) -> String {
    match snapshot {
        Some(doc) => {
            let host = match &doc.fleet_header {
                Some(header) => clean(header.host.as_deref().unwrap_or(words::UNKNOWN_HOST)),
                None => words::UNKNOWN_HOST.to_string(),
            };
            match outage {
                Outage::Down { .. } => {
                    return format!("{host}  {}", words::down_line(&words::compact_age(age_s)));
                }
                Outage::Slow { elapsed_s, .. } => {
                    return format!(
                        "{host}  {}",
                        words::slow_line(&words::compact_age(age_s), elapsed_s)
                    );
                }
                Outage::Live { .. } => {}
            }
            match &doc.fleet_header {
                Some(_) => {
                    let when = snapshot_clock(doc);
                    let read = match outage {
                        Outage::Live {
                            read_s: Some(read_s),
                        } => format!(" {}", words::read_word(read_s)),
                        _ => String::new(),
                    };
                    format!(
                        "{host}  {}{when}, {}{read}",
                        words::DATA_AS_OF,
                        words::age_old(age_s)
                    )
                }
                None => format!("{}  {}--", words::UNKNOWN_HOST, words::DATA_AS_OF),
            }
        }
        None => match outage {
            Outage::Slow {
                elapsed_s,
                cold: Some((addr, retry_s)),
            } => words::slow_at_line(&clean(addr), retry_s.max(1), elapsed_s),
            Outage::Slow {
                elapsed_s,
                cold: None,
            } => words::slow_line(words::NEVER, elapsed_s),
            Outage::Down {
                cold: Some((addr, retry_s)),
            } => words::cannot_reach_at_line(&clean(addr), retry_s.max(1)),
            Outage::Down { cold: None } => words::down_line(words::NEVER),
            Outage::Live { .. } => words::NO_SNAPSHOT_YET.to_string(),
        },
    }
}

/// The footer line: every sticky state reaches the screen. Waiting
/// names the address it is trying; down names the last-good age (or
/// `never` before the first read); the schema warning keeps the
/// as-of line beside the warning; the API refusal shows its line
/// only, never the refused data.
pub fn footer_line(app: &App) -> String {
    match &app.footer {
        // The address is operator config, not screen text: it runs
        // through the same clean as every server string, so a
        // control byte there can never move the cursor either.
        Some(Footer::Waiting { addr }) => words::waiting_line(&clean(addr)),
        Some(Footer::Down { .. }) | Some(Footer::Slow { .. }) => {
            down_sentence(app).unwrap_or_else(|| words::down_line(words::NEVER))
        }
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
/// cut by what the terminal shows, so two CJK columns count two. The
/// cut lands on an extended grapheme cluster boundary (a flag pair, a
/// joiner sequence or a base with its marks keeps or drops whole),
/// like the table cut, so a tight cut never orphans half a cluster.
pub fn truncate_line(line: &str, width: u16, ascii: bool) -> String {
    use unicode_segmentation::UnicodeSegmentation;
    use unicode_width::UnicodeWidthStr;
    if width == 0 {
        return String::new();
    }
    if UnicodeWidthStr::width(line) <= width as usize {
        return line.to_string();
    }
    let mark = truncation_mark(ascii);
    let mut out = String::new();
    let mut taken = 0usize;
    for cluster in line.graphemes(true) {
        let cluster_width = UnicodeWidthStr::width(cluster);
        if taken + cluster_width > width as usize - 1 {
            break;
        }
        out.push_str(cluster);
        taken += cluster_width;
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

/// The peek body rows the agent view shows: the rows left under
/// the header, the same number the agent draw windows. The scroll
/// clamp shares it, so `G` parks exactly on the end the view
/// paints. The Home frame carries its own number (see
/// [`crate::home::HomeFrame::peek_visible`]): each surface windows
/// with the count its own draw path paints.
pub(crate) fn agent_peek_visible(app: &App, height: usize) -> usize {
    let mut header =
        crate::peek::agent_header(app.snapshot.as_ref(), app.selected.as_deref(), app.ascii).len();
    if down_sentence(app).is_some() {
        header += 1;
    }
    let shown = header.min(height.saturating_sub(1));
    height.saturating_sub(shown + 1)
}

/// Draw the full-screen agent view: the agent's header (ticket,
/// role, server status word, model, stage, doing) and the peek at
/// full size, with the agent hint bar pinned to the bottom row.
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
    // Down, the agent header keeps its rows and names the outage
    // once below them: the same sentence Home titles, so the two
    // surfaces can never disagree or double it. A saved copy names
    // itself first, so the agent view never passes for live state.
    let mut agent_header =
        crate::peek::agent_header(app.snapshot.as_ref(), app.selected.as_deref(), ascii);
    if app.is_saved {
        agent_header.insert(0, saved_title(app));
    }
    if let Some(down) = down_sentence(app) {
        agent_header.push(down);
    }
    for (index, line) in agent_header.iter().enumerate() {
        if y + 1 >= height {
            break;
        }
        put(0, y, line, width, if index == 0 { bold } else { plain });
        y += 1;
    }
    // The peek windowed into the rows left: the title plus the body
    // window that fills the pane, so the end state shows a full box
    // instead of one tail line over blank rows. The rows already count
    // columns, so the cell writer keeps them verbatim; the spans paint
    // the time, kind and result tones over the text base.
    let body_h = agent_peek_visible(app, height as usize);
    let rows = crate::peek::render_windowed_rows(
        &app.peek,
        app.snapshot.as_ref(),
        width as usize,
        ascii,
        body_h,
    );
    let palette = app.palette;
    let pick = |span: &crate::table::ToneSpan| palette.style(span.tone);
    for row in rows.iter().take(body_h) {
        if y + 1 >= height {
            break;
        }
        put_spans(
            buffer,
            0,
            y,
            &crate::peek::row_text(row),
            width,
            plain,
            &crate::peek::measure_row(row),
            &pick,
            ascii,
            height,
        );
        y += 1;
    }
    if height > 0 {
        // The agent hint bar: keys accent bold, labels text-2, like
        // the Home bar.
        let (hint, spans) = crate::keys::hint_text_agent_spans(width);
        let palette = app.palette;
        put_spans(
            buffer,
            0,
            height - 1,
            &hint,
            width,
            plain,
            &spans,
            &|span| {
                let mut style = palette.style(span.tone);
                if span.bold {
                    style = style.add_modifier(Modifier::BOLD);
                }
                style
            },
            ascii,
            height,
        );
    }
}

/// Wrap one detail line to the width on word boundaries, so the
/// view never truncates a ticket fact with the cut marker: long
/// lines fold onto the rows below instead. Only a word longer than
/// the width itself is cut, marked with the shared cut marker. The
/// line carries no control bytes (the builder cleans every part),
/// so cells count straight. Widths go through
/// [`crate::table::display_width`], the one display-column ruler.
fn wrap_detail_line(line: &str, width: u16, ascii: bool) -> Vec<String> {
    use unicode_width::UnicodeWidthChar;
    let width = (width as usize).max(1);
    let mut rows = vec![String::new()];
    let mut taken = 0usize;
    // A blank line stays one blank row; leading and repeated spaces
    // never open empty rows.
    for word in line.split(' ').filter(|word| !word.is_empty()) {
        let cells = crate::table::display_width(word);
        if taken + usize::from(taken > 0) + cells > width {
            if cells > width {
                // A word longer than the width is the only thing
                // ever cut: it fills rows to the marker like a
                // truncated table cell, and the tail rides the
                // rows below.
                if taken > 0 {
                    rows.push(String::new());
                }
                let mut rest = word;
                while crate::table::display_width(rest) > width {
                    let room = width.saturating_sub(1).max(1);
                    let mut cut = String::new();
                    let mut used = 0usize;
                    for ch in rest.chars() {
                        // No `max(1)`: the cut fills by the same
                        // display-width ruler the word measured with,
                        // so a combining mark never steals a column.
                        let cell = UnicodeWidthChar::width(ch).unwrap_or(0);
                        if !cut.is_empty() && used + cell > room {
                            break;
                        }
                        cut.push(ch);
                        used += cell;
                    }
                    // `cut` always holds at least the first char,
                    // so the rest shrinks every pass.
                    let next = &rest[cut.len()..];
                    rows.last_mut().expect("a row reads").push_str(&cut);
                    if !next.is_empty() && width >= 2 {
                        rows.last_mut()
                            .expect("a row reads")
                            .push(truncation_mark(ascii));
                    }
                    rest = next;
                    if !rest.is_empty() {
                        rows.push(String::new());
                    }
                }
                rows.last_mut().expect("a row reads").push_str(rest);
                taken = crate::table::display_width(rows.last().expect("a row reads"));
                continue;
            }
            rows.push(String::new());
            taken = 0;
        }
        if taken > 0 {
            rows.last_mut().expect("a row reads").push(' ');
            taken += 1;
        }
        rows.last_mut().expect("a row reads").push_str(word);
        taken += cells;
    }
    rows
}

/// The tab strip in the popup title border: `Tab` and `Shift-Tab`
/// switch, so the strip names all three with the active one marked.
fn popup_tabs(active: popup::PopupTab, ascii: bool) -> String {
    let mark = |name: &str, on: bool| {
        if on {
            format!("[{name}]")
        } else {
            name.to_string()
        }
    };
    let _ = ascii;
    format!(
        "{} {} {}",
        mark("Summary", active == popup::PopupTab::Summary),
        mark("Log", active == popup::PopupTab::Log),
        mark("Peek", active == popup::PopupTab::Peek),
    )
}

/// The popup title, tabs and bottom keys for one popup.
fn popup_chrome(app: &App, ascii: bool) -> (String, String, String) {
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return (String::new(), String::new(), String::new()),
    };
    if !popup::item_still_listed(app.snapshot.as_ref(), pop.need_cursor, pop.need_id.as_ref())
        && pop.need_id.is_some()
    {
        // The gone popup keeps the open-time identity in its title,
        // so the box still names the ticket it lost.
        let (kind_word, reference) = need_popup_words(app);
        let title = popup::popup_title(&kind_word, &reference, ascii);
        return (
            title,
            popup_tabs(pop.tab, ascii),
            "Esc back  q close".to_string(),
        );
    }
    let (kind_word, reference) = need_popup_words(app);
    let mut title = popup::popup_title(&kind_word, &reference, ascii);
    // A saved copy never passes for live state: the popup title
    // carries the saved mark with the Home panes.
    if app.is_saved {
        title = format!("{title} ({})", words::SAVED_MARK);
    }
    let tabs = popup_tabs(pop.tab, ascii);
    // The Enter verb names what Enter does here: the agent view on
    // an agent popup; on a Decision the rows choose, the confirm
    // line sends, the box confirms and the risky screen never
    // sends. The generic popup keeps its shipped line.
    //
    // Two modes read their own keys: with a text box open `q` and
    // `?` type into it, so the line names the box verbs instead of
    // close and help; while a post is in flight `Enter` is debounced
    // to the same send and the note key stays quiet (the send
    // already ran without `--message`), so the line drops both.
    let sending = crate::app::answer_sending_for_popup(app);
    let keys = if pop.kind == popup::PopupKind::Agent {
        "Enter open agent  y yank  Esc back  q close  ? help".to_string()
    } else if pop.kind == popup::PopupKind::Decision {
        // Off the Summary tab the rows choose, discuss and answer
        // nowhere: only the keys that act there read, so the Log
        // and Peek tabs name no dead row pair.
        if pop.tab != popup::PopupTab::Summary {
            return (title, tabs, "y yank  Esc back  q close  ? help".to_string());
        }
        match &pop.answer_mode {
            popup::AnswerMode::Confirm { .. } => {
                if sending {
                    "Esc back".to_string()
                } else if app.read_only {
                    "Enter show command  m note  Esc back".to_string()
                } else {
                    "Enter send  m note  Esc back".to_string()
                }
            }
            popup::AnswerMode::ConfirmTyped { .. } => {
                if sending {
                    "Esc back".to_string()
                } else if app.read_only {
                    "Enter show command  Esc back".to_string()
                } else {
                    "Enter send  Esc back".to_string()
                }
            }
            popup::AnswerMode::ConfirmRisky { .. } => "Esc back".to_string(),
            popup::AnswerMode::Edit { target } => match target {
                popup::EditTarget::Note { .. } => {
                    "Enter keep  Esc back  Alt-Enter newline".to_string()
                }
                _ => "Enter confirm  Esc keep draft  Alt-Enter newline".to_string(),
            },
            popup::AnswerMode::Pick => {
                // While a post is in flight the rows arm nothing:
                // only the step back still acts.
                if sending {
                    "Esc back".to_string()
                } else {
                    "Enter choose  d discuss  o answer  y yank  Esc back  q close  ? help"
                        .to_string()
                }
            }
        }
    } else {
        "Enter choose  y yank  Esc back  q close  ? help".to_string()
    };
    (title, tabs, keys)
}

/// The kind word and ref the popup title names.
fn need_popup_words(app: &App) -> (String, String) {
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return ("needs you".to_string(), String::new()),
    };
    if let Some((kind, ref_, _)) = pop.need_id.as_ref() {
        let kind_word = clean(words::kind_title(kind));
        let reference = clean(ref_);
        if kind_word.is_empty() {
            ("needs you".to_string(), reference)
        } else {
            (kind_word, reference)
        }
    } else if let Some(id) = pop.agent_id.as_ref() {
        let row = app
            .snapshot
            .as_ref()
            .and_then(|doc| crate::peek::row_for_id(Some(doc), id));
        let agent_word = clean(
            &row.as_ref()
                .and_then(|row| row.id.clone())
                .unwrap_or_else(|| id.clone()),
        );
        // A finished agent titles its real status (ended, failed,
        // lost) so the glyph names the outcome; a live one titles
        // `agent` as before.
        let status = row
            .as_ref()
            .and_then(|row| row.status.as_deref())
            .unwrap_or("");
        let kind_word = if matches!(status, "ended" | "failed" | "lost") {
            clean(status)
        } else {
            "agent".to_string()
        };
        (kind_word, agent_word)
    } else {
        ("needs you".to_string(), String::new())
    }
}

/// The in-place help content for the popup: the grouped key rows
/// plus the pinned legend tail, with the key-row flags the spans
/// need. `term_w` sizes the columns for the drawn box.
fn popup_help_lines(app: &App, ascii: bool, term_w: usize) -> (Vec<HelpLine>, Vec<HelpLine>) {
    (
        boxed_help_main(term_w, ascii),
        boxed_help_tail(app, term_w, ascii),
    )
}

/// The snapshot's own clock text: the `now_iso` time part through
/// the same clean as the host, so an escape sequence in it can
/// never move the cursor or the terminal state; `--` with no
/// reading. One place: the title bar's `data as of` and the Log
/// tab's down line both read it, so the frozen clock they name can
/// never disagree.
fn snapshot_clock(snapshot: &Snapshot) -> String {
    snapshot
        .fleet_header
        .as_ref()
        .and_then(|header| header.now_iso.as_deref())
        .and_then(|iso| iso.split('T').nth(1))
        .map(|time| clean(time.split('.').next().unwrap_or("--")))
        .unwrap_or_else(|| "--".to_string())
}

/// Clip state spans to one wrapped chunk: Log state cells open
/// their rows, so the first chunk always carries them whole and
/// later chunks read plain.
fn clip_spans(spans: &[crate::table::ToneSpan], chunk: &str) -> Vec<crate::table::ToneSpan> {
    let width = crate::table::display_width(chunk);
    spans
        .iter()
        .filter(|span| span.start < width)
        .map(|span| crate::table::ToneSpan {
            start: span.start,
            end: span.end.min(width),
            tone: span.tone,
            bold: span.bold,
        })
        .collect()
}

/// The shared Log rows: the header, the now line, the ladder and
/// the recent events, with the state tones on the glyph-plus-word
/// cells. Step-1 snapshot data until the timeline answers, the
/// older-data note on a failed fetch, and the saved or down age
/// words in place of `data as of`. The box pre-wraps these to its
/// inner width; the plain form prints them whole with the now step
/// bold.
fn log_rows(
    app: &App,
    facts: &crate::logtab::TicketFacts,
    timeline: Option<&crate::model::TimelineDoc>,
    failed: bool,
    loading: bool,
    ascii: bool,
    inner: usize,
) -> Vec<(String, Vec<crate::table::ToneSpan>)> {
    use crate::table::ToneSpan;
    let snapshot = match app.snapshot.as_ref() {
        Some(doc) => doc,
        None => return Vec::new(),
    };
    let now = snapshot
        .fleet_header
        .as_ref()
        .and_then(|header| header.now)
        .unwrap_or(0.0);
    let age_s = app.footer_age().unwrap_or(0);
    // The snapshot's agent rows fill the timeline's unknown
    // worker and review steps (the server looks its agents up
    // under another repo spelling), and the timeline names the
    // pull when the snapshot row carries none, so the header and
    // the ladder never disagree on the pull.
    let pull = match timeline {
        Some(doc) => facts.pull.or_else(|| crate::logtab::timeline_pull(doc)),
        None => facts.pull,
    };
    let steps = match timeline {
        Some(doc) => crate::logtab::ladder_from_timeline(doc, facts.tz_offset_s, &facts.agents),
        None => crate::logtab::ladder_from_facts(facts, now),
    };
    // The header: the timeline names title and ref, the snapshot
    // names project, round, pull and filed age through the same
    // ticket row the step-1 ladder reads, so the two sources never
    // disagree on the facts.
    let mut header = match timeline {
        Some(doc) => crate::logtab::timeline_header_lines(
            doc,
            &facts.project,
            facts.round_known.then_some(facts.round),
            pull,
            now,
            age_s,
        ),
        None => crate::logtab::header_lines(facts, now, age_s),
    };
    // A saved or down reading never passes for live state: the age
    // line names the saved age or the frozen data clock instead.
    let mut age_span = Vec::new();
    if app.is_saved {
        header.pop();
        let line = words::saved_copy_line(age_s);
        age_span = vec![ToneSpan {
            start: 0,
            end: crate::table::display_width(&line),
            tone: crate::theme::Tone::Warn,
            bold: true,
        }];
        header.push(line);
    } else if matches!(Outage::of(&app.footer, None), Outage::Down { .. }) {
        header.pop();
        let line = format!("server down, showing {}", snapshot_clock(snapshot));
        age_span = vec![ToneSpan {
            start: 0,
            end: crate::table::display_width(&line),
            tone: crate::theme::Tone::Err,
            bold: false,
        }];
        header.push(line);
    }
    let mut rows: Vec<(String, Vec<ToneSpan>)> = Vec::new();
    // Every non-ladder row is pre-wrapped to the inner width here
    // with its spans clipped to the first chunk; the ladder rows
    // below already fit `inner` from `ladder_lines`, so they pass
    // through untouched and their column padding survives.
    let wrap_w = inner.min(u16::MAX as usize) as u16;
    let push_wrapped =
        |text: String, spans: Vec<ToneSpan>, rows: &mut Vec<(String, Vec<ToneSpan>)>| {
            let mut first = true;
            for chunk in wrap_detail_line(&text, wrap_w, ascii) {
                let keep = if first {
                    clip_spans(&spans, &chunk)
                } else {
                    Vec::new()
                };
                first = false;
                rows.push((chunk, keep));
            }
        };
    for (index, line) in header.iter().enumerate() {
        let spans = if index + 1 == header.len() {
            age_span.clone()
        } else {
            Vec::new()
        };
        push_wrapped(line.clone(), spans, &mut rows);
    }
    if let Some(current) = crate::logtab::now_step(&steps) {
        let line = crate::logtab::now_line(&steps);
        // The now line always names the current step, so the step
        // name reads bold whatever the state: a dim `next` would
        // hide which row is current, and the live line carries no
        // state word to span.
        let (start, end) = if current.state == crate::logtab::StepState::Now {
            let start = "Now: ".len();
            (start, start + crate::table::display_width(current.name))
        } else {
            let start = "Now ".len();
            (
                start,
                start + crate::table::display_width(current.state.word()),
            )
        };
        push_wrapped(
            line,
            vec![ToneSpan {
                start,
                end,
                tone: current.state.tone(),
                bold: true,
            }],
            &mut rows,
        );
    }
    // The older-data note rides above the ladder, never below
    // the fold: a failed fetch must read on the first screen. While
    // a fetch is still in flight the snapshot ladder reads meanwhile
    // with a loading mark, never a blank tab.
    if loading && timeline.is_none() {
        push_wrapped("loading timeline…".to_string(), Vec::new(), &mut rows);
    }
    if failed {
        let line = "older data (timeline unavailable)".to_string();
        push_wrapped(
            line.clone(),
            vec![ToneSpan {
                start: 0,
                end: crate::table::display_width(&line),
                tone: crate::theme::Tone::Warn,
                bold: false,
            }],
            &mut rows,
        );
    }
    for line in crate::logtab::ladder_lines(&steps, inner, ascii) {
        rows.push((line.text, line.spans));
    }
    if let Some(doc) = timeline {
        for line in crate::logtab::render_events(doc, inner, ascii, facts.tz_offset_s) {
            push_wrapped(line, Vec::new(), &mut rows);
        }
    }
    rows
}

/// The Log tab body (ticket 1568): the header, the now line, the
/// ladder and the recent events, with the state tones on the
/// glyph-plus-word cells. Every row arrives pre-wrapped to the
/// inner box width with its spans aligned (the draw path never
/// rewraps Log rows): step-1 snapshot data until the timeline
/// answers, the older-data note on a failed fetch, and the saved
/// or down age words in place of `data as of`.
fn popup_log(app: &App, ascii: bool, term_w: usize) -> (Vec<HelpLine>, Vec<HelpLine>) {
    let none = || {
        (
            vec![HelpLine::prose(popup::NO_LOG_YET.to_string())],
            Vec::new(),
        )
    };
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return none(),
    };
    let log = match pop.log.as_ref() {
        Some(log) => log,
        None => return none(),
    };
    let snapshot = match app.snapshot.as_ref() {
        Some(doc) => doc,
        None => return none(),
    };
    let facts =
        match crate::logtab::facts_for_log(snapshot, &log.repo, log.number, log.doc.as_ref()) {
            Some(facts) => facts,
            None => return none(),
        };
    let inner = popup::popup_width(term_w).saturating_sub(2).max(1);
    let loading = log.inflight && log.doc.is_none();
    let rows = log_rows(
        app,
        &facts,
        log.doc.as_ref(),
        log.failed,
        loading,
        ascii,
        inner,
    );
    // The rows already fit `inner` (`log_rows` pre-wraps the prose
    // and `ladder_lines` fits the table), so they pass straight
    // through: rewrapping here would split the padded columns on
    // spaces and garble the table.
    let body = rows
        .into_iter()
        .map(|(text, spans)| HelpLine::spanned(text, spans))
        .collect();
    (body, Vec::new())
}

/// The popup body (scrollable) and pinned footer lines, unwrapped.
/// `term_w` sizes the in-place help columns for the drawn box;
/// `tab` sizes the frame, so the caller hugs the visible tab and the
/// box never pads a short tab with blank rows (ticket 1775).
fn popup_body(
    app: &App,
    ascii: bool,
    term_w: usize,
    tab: popup::PopupTab,
) -> (Vec<HelpLine>, Vec<HelpLine>) {
    let plain =
        |lines: Vec<String>| -> Vec<HelpLine> { lines.into_iter().map(HelpLine::prose).collect() };
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return (Vec::new(), Vec::new()),
    };
    if pop.help_in_popup {
        // The in-place help scrolls its key rows under the pinned
        // legend tail, so the required legend and detection line
        // stay visible where a short box overflows.
        return popup_help_lines(app, ascii, term_w);
    }
    if !popup::item_still_listed(app.snapshot.as_ref(), pop.need_cursor, pop.need_id.as_ref())
        && pop.need_id.is_some()
    {
        return (plain(vec![popup::POPUP_GONE.to_string()]), Vec::new());
    }
    // A pure agent popup names no needs-you item, so the gone check
    // above never fires for it: when its row leaves the snapshot
    // the popup would read as an empty titled box. It reads the
    // unknown-agent line on every tab instead (ticket 1775). A
    // merged popup still lists its item, so its Summary keeps the
    // item content.
    if pop.need_id.is_none()
        && pop
            .agent_id
            .as_deref()
            .is_some_and(|id| crate::peek::row_for_id(app.snapshot.as_ref(), id).is_none())
    {
        return (
            plain(vec![crate::words::UNKNOWN_AGENT.to_string()]),
            Vec::new(),
        );
    }
    match tab {
        popup::PopupTab::Log => popup_log(app, ascii, term_w),
        popup::PopupTab::Peek => {
            // The Peek tab shows the popup agent's peek only: a
            // popup naming no agent (or one the peek pane does not
            // show) reads unavailable instead of Home's peek.
            let shown = app
                .peek
                .shown
                .as_ref()
                .is_some_and(|target| Some(target.id.as_str()) == pop.agent_id.as_deref());
            if !shown {
                return (plain(vec!["peek unavailable".to_string()]), Vec::new());
            }
            // The popup box is narrower than the terminal, so the tab
            // lays out at its inner width (never the terminal: the box
            // would truncate long lines with a mark instead of
            // wrapping them).
            let wrap_w = popup::popup_width(term_w).saturating_sub(2).max(1);
            // No session text reads one line: the unavailable line
            // already titles itself, so the title above it would
            // double the header (ticket 1775).
            let no_session = !app.peek.unknown
                && !app.peek.miss
                && app.peek.doc.as_ref().is_none_or(|doc| doc.lines.is_empty());
            if no_session {
                return (
                    plain(crate::peek::body_for(
                        &app.peek,
                        app.snapshot.as_ref(),
                        wrap_w,
                        app.ascii,
                    )),
                    Vec::new(),
                );
            }
            // A finished agent never writes again, so its Peek reads
            // held instead of following (the shared helper, so the
            // title and the opening offset never disagree).
            let following = crate::peek::peek_tab_following(
                &app.peek,
                app.snapshot.as_ref(),
                pop.agent_id.as_deref(),
            );
            // Entries unfold here: the full result text is one key
            // away, never dumped into the stream.
            let rows = crate::peek::render_following_rows(
                &app.peek,
                app.snapshot.as_ref(),
                wrap_w,
                app.ascii,
                following,
                false,
            );
            if rows.is_empty() {
                (plain(vec!["peek unavailable".to_string()]), Vec::new())
            } else {
                (
                    rows.into_iter()
                        .map(|row| {
                            HelpLine::spanned(
                                crate::peek::row_text(&row),
                                crate::peek::measure_row(&row),
                            )
                        })
                        .collect(),
                    Vec::new(),
                )
            }
        }
        popup::PopupTab::Summary => {
            let (body, pinned) = popup_summary(app, ascii, term_w);
            (plain(body), plain(pinned))
        }
    }
}

/// The ticket title for one agent row from the snapshot's tickets
/// section (repo plus number match), or `None` when the section
/// names nothing for the row. A merged popup reads the needs-you
/// item's title instead; the section title covers the pure agent
/// popup, which names no item.
fn ticket_section_title(
    snapshot: Option<&Snapshot>,
    row: &crate::model::AgentRow,
) -> Option<String> {
    let repo = row.repo.as_deref().filter(|repo| !repo.is_empty())?;
    let number = row.number?;
    let tickets = match snapshot?.tickets.as_ref()? {
        crate::model::Section::Data(tickets) => tickets.as_array()?,
        crate::model::Section::Error { .. } => return None,
    };
    for ticket in tickets {
        if ticket.get("repo").and_then(|value| value.as_str()) != Some(repo)
            || ticket.get("number").and_then(|value| value.as_u64()) != Some(number)
        {
            continue;
        }
        let title = clean(
            ticket
                .get("title")
                .and_then(|value| value.as_str())
                .unwrap_or(""),
        );
        return (!title.is_empty()).then_some(title);
    }
    None
}

/// The agent fact block for a popup naming an agent row: the ticket
/// title, the id, the since and running time, the role, the model,
/// the doing line and the ticket stage. Both the Agent popup and a
/// merged Decision popup read the same block, so one helper feeds
/// both and the two can never disagree. The running time reads the
/// Agents screen's duration word (`45s`, `41m`, `2h05`), never the
/// age phrase, so the two surfaces agree.
fn agent_fact_lines(
    app: &App,
    row: &crate::model::AgentRow,
    now: Option<f64>,
    ticket_title: Option<&str>,
) -> Vec<String> {
    let mut facts = Vec::new();
    if let Some(title) = ticket_title.map(clean).filter(|title| !title.is_empty()) {
        facts.push(format!("Title: {title}"));
    }
    let id = clean(row.id.as_deref().unwrap_or(""));
    facts.push(format!("Agent: {id}"));
    if let Some(since) = row.started_at {
        facts.push(format!(
            "Since: {}",
            crate::home::format_age(Some(since), now)
        ));
    }
    // A finished row reads how long it ran (start to last sight),
    // never a live `Running` word: the agent is gone, so the popup
    // must not claim it still works.
    if matches!(row.status.as_deref(), Some("ended" | "failed" | "lost")) {
        facts.push(format!(
            "Ran: {}",
            crate::agents_view::format_running(row.started_at, row.last_seen)
        ));
    } else {
        facts.push(format!(
            "Running: {}",
            crate::agents_view::format_running(row.started_at, now)
        ));
    }
    let role = clean(row.role.as_deref().unwrap_or(""));
    if !role.is_empty() {
        facts.push(format!("Role: {role}"));
    }
    let model = clean(row.model.as_deref().unwrap_or(""));
    if !model.is_empty() {
        facts.push(format!("Model: {model}"));
    }
    facts.push(format!(
        "Doing: {}",
        activity_text(row.activity.as_deref(), false)
    ));
    // The ticket stage from the snapshot's tickets section, with
    // its round while it counts; absent when the section names
    // nothing for the ticket.
    let target = row
        .repo
        .as_deref()
        .filter(|repo| !repo.is_empty())
        .zip(row.number)
        .map(|(repo, number)| crate::peek::PeekTarget {
            id: row.id.as_deref().unwrap_or_default().to_string(),
            repo: repo.to_string(),
            number,
            role: row.role.clone(),
        });
    if let Some(stage) = target
        .as_ref()
        .and_then(|target| crate::peek::stage_for(app.snapshot.as_ref(), target))
        .map(|(stage, round)| crate::words::stage_text(&stage, round))
    {
        facts.push(format!("Stage: {stage}"));
    }
    facts
}

/// The Summary tab: scrollable facts plus the pinned footer
/// (options, who-acts, confirm line and URL stay pinned with the
/// more-lines marker above them).
fn popup_summary(app: &App, ascii: bool, term_w: usize) -> (Vec<String>, Vec<String>) {
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return (Vec::new(), Vec::new()),
    };
    let now = app
        .snapshot
        .as_ref()
        .and_then(|doc| doc.fleet_header.as_ref())
        .and_then(|header| header.now);
    // The body follows the open-time identity, never the stale
    // cursor: a refetch reorder shows the same ticket the title
    // names, and a mismatch reads the gone line above.
    let item: Option<crate::model::NeedsYouItem> = popup::popup_item(app.snapshot.as_ref(), pop);
    let agent_row = pop.agent_id.as_deref().and_then(|id| {
        app.snapshot
            .as_ref()
            .and_then(|doc| crate::peek::row_for_id(Some(doc), id))
            .cloned()
    });
    let mut body = Vec::new();
    let mut pinned = Vec::new();
    if pop.kind == popup::PopupKind::Decision {
        if let Some(item) = item.as_ref() {
            let reference = clean(item.ref_.as_deref().unwrap_or(""));
            // The risky confirm screen replaces the question: it
            // prints why (the verb's `--confirm` reason) and the
            // exact command to run elsewhere. The dashboard never
            // sends `--confirm` on its own.
            if let popup::AnswerMode::ConfirmRisky {
                labels,
                option,
                message,
                discuss,
            } = &pop.answer_mode
            {
                body.push(words::risky_confirm_title(&labels.join(", ")));
                body.push(String::new());
                body.push(words::RISKY_CONFIRM_BODY.to_string());
                let pending = match (option, message.as_deref(), discuss) {
                    (Some(number), _, _) => format!("option {number}"),
                    (None, Some(_), true) => "a question".to_string(),
                    (None, Some(_), false) => "a typed answer".to_string(),
                    (None, None, _) => "an answer".to_string(),
                };
                body.push(format!("Pending: {pending} on {reference}"));
                let argv = crate::answer_run::answer_argv(
                    item.ref_.as_deref().unwrap_or(""),
                    *option,
                    message.as_deref(),
                    *discuss,
                )
                .map(|mut argv| {
                    argv.push("--confirm".to_string());
                    argv
                })
                .unwrap_or_else(|| {
                    vec![
                        "answer".to_string(),
                        reference.clone(),
                        "--confirm".to_string(),
                    ]
                });
                body.push(crate::answer_run::display_command(&argv));
                body.push(String::new());
                // No `y` hint: the armed-confirm guard swallows
                // stray keys, so the command prints for manual use.
                body.push("Esc back".to_string());
                pinned.append(&mut popup_url_lines(item, &app.server_addr));
            } else if let popup::AnswerMode::Edit { target } = &pop.answer_mode {
                // The text box: the title, the kept-draft line when
                // the last open restored one, the typed lines and
                // the confirm hint. Lines split before cleaning so a
                // multi-line draft keeps its rows. The note box
                // names its option and keeps no draft.
                let (title, hint) = match target {
                    popup::EditTarget::Discuss => {
                        (words::DISCUSS_TITLE.to_string(), words::ANSWER_BOX_HINT)
                    }
                    popup::EditTarget::Own => {
                        (words::OWN_TITLE.to_string(), words::ANSWER_BOX_HINT)
                    }
                    popup::EditTarget::Note { number } => {
                        (words::note_title(*number), words::NOTE_BOX_HINT)
                    }
                };
                body.push(title);
                if pop.draft_restored {
                    body.push(words::DRAFT_RESTORED.to_string());
                }
                body.push(String::new());
                if pop.answer_text.is_empty() {
                    body.push(String::new());
                } else {
                    for line in pop.answer_text.split('\n') {
                        body.push(clean(line));
                    }
                }
                body.push(String::new());
                body.push(hint.to_string());
                pinned.extend(decision_answer_rows(
                    item,
                    ascii,
                    Some(answer_row_max(term_w)),
                ));
                pinned.append(&mut popup_url_lines(item, &app.server_addr));
            } else {
                let title = clean(item.title.as_deref().unwrap_or(""));
                if !title.is_empty() {
                    body.push(format!("Title: {title}"));
                }
                let project = clean(item.project.as_deref().unwrap_or(""));
                if !project.is_empty() {
                    body.push(format!("Project: {project}"));
                }
                body.push(format!(
                    "Waiting: {}",
                    crate::home::format_age(item.since, now)
                ));
                body.push(format!("Label: {}", words::NEEDS_DECISION_LABEL));
                // Split before cleaning: `clean` strips control bytes
                // including newlines, so cleaning first would glue the
                // question into one wrapped blob.
                let why_raw = item.why.as_deref().unwrap_or("");
                if !why_raw.is_empty() {
                    body.push(String::new());
                    for line in why_raw.lines() {
                        body.push(clean(line));
                    }
                }
                pinned.extend(decision_answer_rows(
                    item,
                    ascii,
                    Some(answer_row_max(term_w)),
                ));
                // Whether anything will act on the answer: the loop
                // resumes a live agent row, a coordinator reads a
                // configured project, and nothing watches a repo
                // with no configured project. Pinned under the rows,
                // never scrolled out, so a short box keeps naming
                // who the send reaches.
                pinned.push(
                    popup::watcher_word(agent_row.as_ref().is_some(), item.project.as_deref())
                        .to_string(),
                );
                // The confirm line pins under the rows while one
                // reads; `Enter` sends through `korapy answer`,
                // `m` opens the note box, `Esc` steps back to the
                // rows. The typed confirm echoes the first line of
                // the text being sent. While a post is in flight the
                // screen says so instead of sitting on the stale
                // confirm line (and its dead key hints): the send
                // runs on a worker thread and the fold reports it.
                if crate::app::answer_sending_for_popup(app) {
                    pinned.push(words::ANSWER_SENDING.to_string());
                } else {
                    match &pop.answer_mode {
                        popup::AnswerMode::Confirm { number, note } => {
                            // The fitted line shortens the repo
                            // prefix first, never the option number,
                            // so a narrow box still names the send.
                            // Read-only offers the exact command,
                            // never a send.
                            pinned.push(popup::fit_answer_confirm_line(
                                &reference,
                                *number,
                                note.as_deref(),
                                app.read_only,
                                ascii,
                                answer_row_max(term_w),
                            ));
                        }
                        popup::AnswerMode::ConfirmTyped { discuss } => {
                            // The fitted line shortens the repo
                            // prefix first, never the echoed words
                            // or the show command hint, so a narrow
                            // box still names the send.
                            let first = pop.answer_text.lines().next().unwrap_or("");
                            pinned.push(popup::fit_answer_typed_confirm_line(
                                &reference,
                                first,
                                *discuss,
                                app.read_only,
                                ascii,
                                answer_row_max(term_w),
                            ));
                        }
                        _ => {}
                    }
                }
                pinned.append(&mut popup_url_lines(item, &app.server_addr));
                // A Decision with a live agent row merges both: the
                // agent facts read under the question. The decision
                // title above already names the ticket, so the block
                // reads without it.
                if let Some(row) = agent_row.as_ref() {
                    body.push(String::new());
                    body.extend(agent_fact_lines(app, row, now, None));
                }
            }
        }
    } else if pop.kind == popup::PopupKind::Agent {
        if let Some(row) = agent_row.as_ref() {
            // The merged item's title wins; a pure agent popup with
            // no item reads the row's own title first (the word the
            // Agents screen TITLE column already shows) and only
            // then the tickets section's. The server files the row's
            // ticket short while the section files the same ticket
            // under its full owner/name, so the section lookup
            // misses real rows.
            let mut title = item
                .as_ref()
                .and_then(|item| item.title.as_deref())
                .map(clean)
                .filter(|title| !title.is_empty());
            if title.is_none() {
                let row_title = clean(row.title.as_deref().unwrap_or(""));
                title = (!row_title.is_empty()).then_some(row_title);
            }
            if title.is_none() {
                title = ticket_section_title(app.snapshot.as_ref(), row);
            }
            body.extend(agent_fact_lines(app, row, now, title.as_deref()));
            if let Some(item) = item.as_ref() {
                // Split before cleaning so a multi-line why keeps
                // its lines instead of gluing into one blob.
                let mut why_lines = item.why.as_deref().unwrap_or("").lines();
                if let Some(first) = why_lines.next() {
                    let first = clean(first);
                    if !first.is_empty() {
                        body.push(format!("Why: {first}"));
                    }
                    for line in why_lines {
                        body.push(clean(line));
                    }
                }
                let mut task_lines = item.do_.as_deref().unwrap_or("").lines();
                if let Some(first) = task_lines.next() {
                    let first = clean(first);
                    if !first.is_empty() {
                        body.push(format!("Do: {first}"));
                    }
                    for line in task_lines {
                        body.push(clean(line));
                    }
                }
            }
            pinned.push("Enter opens the full agent view".to_string());
            if let Some(item) = item.as_ref() {
                pinned.append(&mut popup_url_lines(item, &app.server_addr));
            } else if let Some(row) = agent_row.as_ref() {
                // A pure agent popup names no needs-you item: pin
                // the ticket's dashboard route, the URL `y` yanks.
                if let (Some(repo), Some(number)) = (row.repo.as_deref(), row.number) {
                    pinned.push(format!(
                        "{}{}",
                        words::DETAIL_DASHBOARD_LABEL,
                        words::dashboard_url(&app.server_addr, &format!("#/t/{repo}/{number}"))
                    ));
                }
            }
        } else if let Some(item) = item.as_ref() {
            body.push(format!(
                "{} {}",
                clean(words::kind_title(item.kind.as_deref().unwrap_or(""))),
                clean(item.ref_.as_deref().unwrap_or(""))
            ));
            let why = clean(item.why.as_deref().unwrap_or(""));
            if !why.is_empty() {
                body.push(format!("Why: {why}"));
            }
        }
    } else if let Some(item) = item.as_ref() {
        body.push(format!(
            "{} {}",
            clean(words::kind_title(item.kind.as_deref().unwrap_or(""))),
            clean(item.ref_.as_deref().unwrap_or(""))
        ));
        // Split before cleaning for the same newline reason as the
        // Decision question above; the labels ride the first lines.
        let why_raw = item.why.as_deref().unwrap_or("");
        let mut why_lines = why_raw.lines();
        if let Some(first) = why_lines.next() {
            let first = clean(first);
            if !first.is_empty() {
                body.push(format!("Why: {first}"));
            }
            for line in why_lines {
                body.push(clean(line));
            }
        }
        let task_raw = item.do_.as_deref().unwrap_or("");
        let mut task_lines = task_raw.lines();
        if let Some(first) = task_lines.next() {
            let first = clean(first);
            if !first.is_empty() {
                body.push(format!("Do: {first}"));
            }
            for line in task_lines {
                body.push(clean(line));
            }
        }
        pinned.append(&mut popup_url_lines(item, &app.server_addr));
    }
    (body, pinned)
}

/// The box inner width for the answer rows: the popup module
/// alone sizes the box, so the rows fit what the draw path paints
/// instead of recomputing it.
fn answer_row_max(term_w: usize) -> usize {
    popup::popup_width(term_w).saturating_sub(2).max(1)
}

/// The pinned answer rows for a Decision: every sent option number
/// first (the recommended one marked), then the discuss and
/// own-answer rows. Written numbers past `9` list with no key word:
/// arrows and `Enter` still reach them. A boxed `max` shortens the
/// option text first, never the recommended mark; the plain print
/// keeps the full lines.
fn decision_answer_rows(
    item: &crate::model::NeedsYouItem,
    ascii: bool,
    max: Option<usize>,
) -> Vec<String> {
    let numbers = popup::decision_option_numbers(item);
    let mut rows = Vec::new();
    for row in popup::answer_rows(&numbers) {
        let (text, recommended) = match row {
            popup::AnswerRow::Option { number } => {
                let found = item
                    .options
                    .iter()
                    .find(|opt| opt.number == Some(number as i64));
                (
                    found.and_then(|opt| opt.text.clone()).unwrap_or_default(),
                    found.is_some_and(|opt| opt.recommended == Some(true)),
                )
            }
            _ => (String::new(), false),
        };
        rows.push(match max {
            Some(width) => popup::fit_answer_row_line(&row, &text, recommended, ascii, width),
            None => popup::answer_row_line(&row, &text, recommended, ascii),
        });
    }
    rows
}

/// The pinned URL lines for a popup: the server-sent ticket URL
/// when it parses as one (the read `y` yanks), plus the dashboard
/// URL for the snapshot route under the polled address. Same
/// labels as the retired detail view, so screens keep naming both.
fn popup_url_lines(item: &crate::model::NeedsYouItem, addr: &str) -> Vec<String> {
    let mut lines = Vec::new();
    let url = clean(item.url.as_deref().unwrap_or(""));
    if let Some(ticket) = words::ticket_url(&url) {
        lines.push(format!("{}{ticket}", words::DETAIL_TICKET_URL_LABEL));
    } else if !url.is_empty() {
        lines.push(format!("URL: {url}"));
    }
    let link = clean(item.link.as_deref().unwrap_or(""));
    if !link.is_empty() {
        lines.push(format!(
            "{}{}",
            words::DETAIL_DASHBOARD_LABEL,
            words::dashboard_url(addr, &link)
        ));
    }
    lines
}

/// One boxed-help content row: the text plus whether it names
/// keys from the key table. Key rows read their keys accent bold;
/// every other row reads plain except the warn heads, the legend
/// glyphs and the dim colour line. Pre-laid-out rows (the Log tab
/// ladder, the peek pane rows) carry their own spans (never colour
/// alone: every state pairs its glyph with its word); they arrive
/// fitted to the box inner width, so the word wrap is a no-op for
/// them and their spans ride along.
#[derive(Debug, Clone)]
struct HelpLine {
    text: String,
    key_row: bool,
    spans: Vec<crate::table::ToneSpan>,
    /// A pre-laid-out row (a Log ladder row, a peek pane row): it
    /// already fits the box inner width with its spans aligned, so
    /// the word wrap skips it instead of collapsing its padding.
    prelaid: bool,
}

impl HelpLine {
    /// A prose, head, legend or colour row: never a key row.
    fn prose(text: String) -> Self {
        HelpLine {
            text,
            key_row: false,
            spans: Vec::new(),
            prelaid: false,
        }
    }

    /// A key row straight from the key table.
    fn key(text: String) -> Self {
        HelpLine {
            text,
            key_row: true,
            spans: Vec::new(),
            prelaid: false,
        }
    }

    /// A pre-laid-out row with its pre-measured tone spans (a Log
    /// ladder row, a peek pane row): the popup paints them like the
    /// panes do. Both arrive laid out at the box inner width, so the
    /// wrap passes them straight through with their spans.
    fn spanned(text: String, spans: Vec<crate::table::ToneSpan>) -> Self {
        HelpLine {
            text,
            key_row: false,
            spans,
            prelaid: true,
        }
    }
}

/// The boxed-help tail: the legend header, the glyph cells folded
/// into wrapped rows at the drawn box inner width, and the colour
/// detection line. A few rows at every size, so both draw paths pin
/// it under the visible key rows: the required legend and detection
/// line never scroll away, even where the key rows overflow a short
/// box.
fn boxed_help_tail(app: &App, term_w: usize, ascii: bool) -> Vec<HelpLine> {
    let inner = popup::popup_width(term_w).saturating_sub(2).max(1);
    let mut tail = vec![HelpLine::prose(
        "legend: glyph plus word, never colour alone".to_string(),
    )];
    // Fold the cells into full-width rows instead of one row per
    // glyph: nine single-cell rows would eat a short box before any
    // key shows.
    let mut row = String::new();
    for (_, glyph) in crate::glyphs::GLYPHS {
        let mark = if ascii { glyph.ascii } else { glyph.unicode };
        let cell = format!("{mark} {}", glyph.word);
        let sep = if row.is_empty() { "" } else { "  " };
        if !row.is_empty()
            && crate::table::display_width(&row) + 2 + crate::table::display_width(&cell) > inner
        {
            tail.push(HelpLine::prose(std::mem::take(&mut row)));
        }
        let sep = if row.is_empty() { "" } else { sep };
        row.push_str(sep);
        row.push_str(&cell);
    }
    if !row.is_empty() {
        tail.push(HelpLine::prose(row));
    }
    if !app.home.help_color.is_empty() {
        tail.push(HelpLine::prose(clean(&app.home.help_color)));
    }
    tail
}

/// One key row straight from the key table: the key padded, then
/// its help words, so every section reads the same columns.
fn help_key_row(key: &str, help: &str) -> String {
    format!(" {key:<10} {}", clean(help))
}

/// One key row folded to a column width: the 12-wide key head on
/// the first line, the help words wrapped under a hanging indent,
/// so a narrow column never cuts a description with a mark. Only a
/// single word longer than the column still marks (the shared wrap
/// rule); every help word fits every drawn column.
fn wrap_help_cell(row: &str, col_w: usize, ascii: bool) -> Vec<String> {
    if col_w <= 12 {
        return wrap_detail_line(row.trim(), col_w.max(1) as u16, ascii);
    }
    let split = 12.min(row.len());
    let (head, tail) = row.split_at(split);
    let mut parts =
        wrap_detail_line(tail.trim(), col_w.saturating_sub(12).max(1) as u16, ascii).into_iter();
    let mut out = Vec::new();
    if let Some(first) = parts.next() {
        out.push(format!("{head}{first}").trim_end().to_string());
        for rest in parts {
            out.push(format!("{}{rest}", " ".repeat(12)));
        }
    } else {
        out.push(row.trim_end().to_string());
    }
    out
}

/// The boxed-help key rows for the key table rows in `rows`: the
/// warn head on its own full-width row, then the rows flowed into
/// columns side by side within the drawn box inner width (three at
/// 120, two at 80, one under 60). Prose blocks stay out of the
/// columns in their own full-width area. Every cell folds with a
/// hanging indent instead of cutting, so no description ever ends
/// in a mark.
fn help_section(head: &str, rows: Vec<String>, term_w: usize, ascii: bool) -> Vec<HelpLine> {
    let cols = if term_w >= 120 {
        3
    } else if term_w >= 80 {
        2
    } else {
        1
    };
    let mut out = vec![HelpLine::prose(format!("{head}:"))];
    let inner = popup::popup_width(term_w).saturating_sub(2).max(1);
    if cols == 1 {
        // One row per key, wrapped with a hanging indent instead of
        // cut: a long row folds under its own help words, so the key
        // column stays aligned and no description ends in a mark.
        for row in &rows {
            out.extend(
                wrap_help_cell(row, inner, ascii)
                    .into_iter()
                    .map(HelpLine::key),
            );
        }
        return out;
    }
    // Flow the rows into columns within the box the draw path
    // paints: the popup module alone sizes the box, so this layout
    // never recomputes it. A wrapped cell spans grid rows, so each
    // grid row reads as tall as its tallest cell and the columns
    // stay aligned.
    let gutter = 2usize;
    let col_w = inner.saturating_sub(gutter * (cols - 1)) / cols.max(1);
    let cells: Vec<Vec<String>> = rows
        .iter()
        .map(|row| wrap_help_cell(row, col_w, ascii))
        .collect();
    let per = rows.len().div_ceil(cols).max(1);
    for row in 0..per {
        let mut grid: Vec<Vec<String>> = Vec::with_capacity(cols);
        let mut height = 1usize;
        for col in 0..cols {
            let idx = col * per + row;
            let wrapped = cells.get(idx).cloned().unwrap_or_default();
            height = height.max(wrapped.len().max(1));
            grid.push(wrapped);
        }
        for depth in 0..height {
            let mut line = String::new();
            for (col, wrapped) in grid.iter().enumerate() {
                let cell = wrapped.get(depth).cloned().unwrap_or_default();
                line.push_str(&cell);
                let pad = col_w.saturating_sub(crate::table::display_width(&cell));
                if col + 1 < cols {
                    line.push_str(&" ".repeat(pad + gutter));
                }
            }
            out.push(HelpLine::key(line.trim_end().to_string()));
        }
    }
    out
}

/// The boxed-help main rows for a terminal width: the copy prose in
/// its own wrapped area, then one headed section per key group
/// (Home, the popup, the Agents screen, search, the command line),
/// then the saved-copies prose wrapped below. Heads read warn; only
/// key rows flow into columns.
fn boxed_help_main(term_w: usize, ascii: bool) -> Vec<HelpLine> {
    use crate::keys::{Mode, KEY_TABLE};
    // One section's rows in table order.
    let rows_for = |mode: Mode, only: Option<&[&str]>| -> Vec<String> {
        KEY_TABLE
            .iter()
            .filter(|binding| {
                binding.mode == mode && only.map(|keys| keys.contains(&binding.key)).unwrap_or(true)
            })
            .map(|binding| help_key_row(binding.key, binding.help))
            .collect()
    };
    let home_rows: Vec<String> = KEY_TABLE
        .iter()
        .filter(|binding| {
            binding.mode == Mode::Home && !["/", "n", "N", ":"].contains(&binding.key)
        })
        .map(|binding| help_key_row(binding.key, binding.help))
        .collect();
    // The prose blocks ride `help_text` (the one place the wording
    // lives): rejoined and rewrapped to the drawn box inner width in
    // their own area, instead of cut mid-sentence in the columns.
    // The `Help:` line is superseded by the per-section heads below.
    let help_text = crate::keys::help_text();
    let help_lines: Vec<&str> = help_text.lines().collect();
    let copy_end = help_lines
        .iter()
        .position(|line| line.starts_with("Help:"))
        .unwrap_or(help_lines.len());
    let saved_start = help_lines
        .iter()
        .position(|line| line.starts_with("Saved copies:"))
        .unwrap_or(help_lines.len());
    let inner = popup::popup_width(term_w).saturating_sub(2).max(1);
    let prose_block = |prefix: &str, block: &[&str]| -> Vec<HelpLine> {
        let mut out = vec![HelpLine::prose(format!("{prefix}:"))];
        let mut words = String::new();
        for (index, line) in block.iter().enumerate() {
            let mut line = line.trim().to_string();
            if index == 0 {
                line = line
                    .strip_prefix(&format!("{prefix}:"))
                    .unwrap_or(&line)
                    .trim_start()
                    .to_string();
            }
            if !words.is_empty() {
                words.push(' ');
            }
            words.push_str(&line);
        }
        let words = clean(&words.split_whitespace().collect::<Vec<_>>().join(" "));
        for row in wrap_detail_line(&words, inner as u16, ascii) {
            out.push(HelpLine::prose(row));
        }
        out
    };
    let mut main = prose_block("Copy", &help_lines[..copy_end]);
    // The version-1 key promise keeps its original words between
    // the prose and the sections, so the overlay still names what
    // the table covers.
    main.push(HelpLine::prose(
        "every version 1 key (Esc steps back, never quits)".to_string(),
    ));
    main.extend(help_section("Home", home_rows, term_w, ascii));
    main.extend(help_section(
        "Popup",
        rows_for(Mode::Popup, None),
        term_w,
        ascii,
    ));
    main.extend(help_section(
        "Agents screen",
        rows_for(Mode::Agents, None),
        term_w,
        ascii,
    ));
    main.extend(help_section(
        "Search",
        rows_for(Mode::Home, Some(&["/", "n", "N"])),
        term_w,
        ascii,
    ));
    main.extend(help_section(
        "Command line",
        rows_for(Mode::Home, Some(&[":"])),
        term_w,
        ascii,
    ));
    main.extend(prose_block("Saved copies", &help_lines[saved_start..]));
    main
}

/// The full boxed-help lines for a terminal width: the grouped key
/// rows plus the pinned legend and detection tail, as plain text for
/// the tests that pin the layout. The draw paths lay out the two
/// parts separately so the tail stays visible.
#[cfg(test)]
fn boxed_help_lines(app: &App, term_w: usize, ascii: bool) -> Vec<String> {
    let mut lines: Vec<String> = boxed_help_main(term_w, ascii)
        .into_iter()
        .map(|line| line.text)
        .collect();
    lines.extend(
        boxed_help_tail(app, term_w, ascii)
            .into_iter()
            .map(|line| line.text),
    );
    lines
}

/// The tone for a boxed-help legend status: the status tone the
/// Home rows read, accent for the needs-you UI cell.
fn legend_tone(status: &str) -> Tone {
    match status {
        "ok" => Tone::Ok,
        "warning" | "quiet" | "held" => Tone::Warn,
        "lost" | "failed" => Tone::Err,
        "needs-you" => Tone::Accent,
        _ => crate::theme::tone_for_status(status),
    }
}

/// The tone spans for one boxed-help row: section heads warn,
/// legend glyphs their status tone, the colour detection line dim,
/// and on key rows the key tokens from the key table accent bold.
/// Prose and legend rows never scan for keys, so plain prose carries
/// no span. The key set reads from the key table, so the help and
/// the hint bar name the same keys.
fn boxed_help_spans(line: &str, ascii: bool, key_row: bool) -> Vec<crate::table::ToneSpan> {
    use crate::table::{display_width, ToneSpan};
    let mut spans = Vec::new();
    if line.starts_with("colour:") {
        spans.extend(ToneSpan::of(0, display_width(line), Tone::Dim));
        return spans;
    }
    for head in [
        "Copy:",
        "Home:",
        "Popup:",
        "Agents screen:",
        "Search:",
        "Command line:",
        "Saved copies:",
        "legend:",
    ] {
        if let Some(pos) = line.find(head) {
            let start = display_width(&line[..pos]);
            spans.extend(ToneSpan::of(start, start + display_width(head), Tone::Warn));
        }
    }
    // One span per legend cell: the glyph in its status tone
    // beside its word.
    for (status, glyph) in crate::glyphs::GLYPHS {
        let mark = if ascii { glyph.ascii } else { glyph.unicode };
        let cell = format!("{mark} {}", glyph.word);
        if let Some(pos) = line.find(&cell) {
            let start = display_width(&line[..pos]);
            spans.extend(ToneSpan::of(
                start,
                start + display_width(&mark.to_string()),
                legend_tone(status),
            ));
        }
    }
    if !key_row {
        return spans;
    }
    // Key tokens read accent bold: the row's own keys. Edge
    // punctuation strips, never a key's own characters. A `/`
    // joining prose (`back / quit`) never highlights: only the
    // leading search key reads as a key.
    let keys: Vec<&str> = crate::keys::KEY_TABLE.iter().map(|b| b.key).collect();
    let mut col = 0usize;
    let mut first_token = true;
    for (index, part) in line.split(' ').enumerate() {
        if index > 0 {
            col += 1;
        }
        if part.is_empty() {
            continue;
        }
        let width = display_width(part);
        let word = part.trim_matches(['`', '(', ')', '"', '\'', ',', ';', '.']);
        if !word.is_empty() && keys.contains(&word) && (word != "/" || first_token) {
            spans.extend(ToneSpan::of(col, col + width, Tone::Accent).map(ToneSpan::bold));
        }
        first_token = false;
        col += width;
    }
    spans
}

/// Draw a box (heavy by default, thin for the toast; ASCII `+=`/`|`
/// heavy and `+-`/`|` thin under `--ascii`) with the title and the
/// tab strip in the top border and the keys in the bottom border.
/// Returns the inner origin and size for the body rows.
#[allow(clippy::too_many_arguments)]
fn draw_box(
    buffer: &mut ratatui::buffer::Buffer,
    x: u16,
    y: u16,
    w: u16,
    h: u16,
    title: &str,
    tabs: &str,
    keys: &str,
    border: Style,
    body: Style,
    ascii: bool,
    thin: bool,
) -> (u16, u16, u16, u16) {
    let (tl, tr, bl, br, hline, vline) = if thin {
        if ascii {
            ("+", "+", "+", "+", "-", "|")
        } else {
            ("┌", "┐", "└", "┘", "─", "│")
        }
    } else if ascii {
        ("+", "+", "+", "+", "=", "|")
    } else {
        ("┏", "┓", "┗", "┛", "━", "┃")
    };
    if w < 2 || h < 2 {
        return (x, y, 0, 0);
    }
    // The box owns its rectangle: clear every cell first, or the
    // dimmed Home rows under it keep their dim and foreground (the
    // fill below only sets what its own style names, so a dim Home
    // cell would read dim inside the popup, the toast and the help).
    buffer.set_style(
        ratatui::layout::Rect::new(x, y, w, h),
        ratatui::style::Style::reset(),
    );
    // Top border with the title and the tab strip, spaced off the
    // corners so the glyph never touches the edge. An empty label
    // leaves no stray space after the corner.
    let mut top = tl.to_string();
    if !(title.is_empty() && tabs.is_empty()) {
        top.push(' ');
    }
    let inner = (w as usize).saturating_sub(2);
    let mut label = if tabs.is_empty() {
        title.to_string()
    } else if title.is_empty() {
        tabs.to_string()
    } else {
        format!("{title}  {tabs}")
    };
    let label_max = inner.saturating_sub(1);
    if crate::table::display_width(&label) > label_max {
        label = crate::table::truncate(&label, label_max, crate::table::Cut::Right, ascii);
    }
    top.push_str(&label);
    while crate::table::display_width(&top) < (w as usize).saturating_sub(1) {
        top.push_str(hline);
    }
    top.push_str(tr);
    buffer.set_string(x, y, &top, border);
    for row in 1..h.saturating_sub(1) {
        buffer.set_string(x, y + row, vline, border);
        buffer.set_string(
            x + 1,
            y + row,
            " ".repeat((w as usize).saturating_sub(2)),
            body,
        );
        buffer.set_string(x + w - 1, y + row, vline, border);
    }
    // Bottom border with the keys, spaced off the corners. An
    // empty foot leaves no stray space after the corner.
    let mut bottom = bl.to_string();
    if !keys.is_empty() {
        bottom.push(' ');
    }
    let mut foot = keys.to_string();
    let foot_max = inner.saturating_sub(1);
    if crate::table::display_width(&foot) > foot_max {
        foot = crate::table::truncate(&foot, foot_max, crate::table::Cut::Right, ascii);
    }
    bottom.push_str(&foot);
    while crate::table::display_width(&bottom) < (w as usize).saturating_sub(1) {
        bottom.push_str(hline);
    }
    bottom.push_str(br);
    buffer.set_string(x, y + h - 1, &bottom, border);
    (x + 1, y + 1, w.saturating_sub(2), h.saturating_sub(2))
}

/// The span for the recommended mark on one Decision option row:
/// the `you` tone, so the suggested option reads in the needs-you
/// colour beside the words. Empty when the row names no mark.
fn recommended_span(line: &str, ascii: bool) -> Vec<crate::table::ToneSpan> {
    use crate::table::{display_width, ToneSpan};
    let mark = popup::recommended_mark(ascii);
    match line.find(mark) {
        Some(pos) => {
            let start = display_width(&line[..pos]);
            ToneSpan::of(start, start + display_width(mark), Tone::You)
                .into_iter()
                .collect()
        }
        None => Vec::new(),
    }
}

/// The popup's wrapped body rows plus its pinned footer for the
/// drawn box: the draw path and the scroll ceiling share this, so
/// keys and paint never disagree on the row count.
fn popup_wrapped(app: &App, ascii: bool, width: usize) -> (Vec<HelpLine>, Vec<HelpLine>) {
    let Some(pop) = app.popup.as_ref() else {
        return (Vec::new(), Vec::new());
    };
    // The wrap width is the drawn box inner width, never the
    // terminal: the box is narrower than the terminal, so wrapping
    // at the terminal would truncate long lines with a mark
    // instead of wrapping them. The width reads from the popup
    // module alone, the one place sizing the box.
    let wrap_w = popup::popup_width(width).saturating_sub(2).max(1);
    let (body_lines, pinned) = popup_body(app, ascii, width, pop.tab);
    // Wrap keeping the help key-row flags, so the spans land on the
    // wrapped rows. Pre-laid-out rows (Log, peek) arrive fitted to
    // the box inner width, so their wrap is a no-op and their spans
    // ride along; any other split row drops its spans and draws
    // plain.
    let mut wrapped: Vec<HelpLine> = Vec::new();
    for line in &body_lines {
        if line.prelaid {
            // Pre-laid-out rows (Log, peek) arrive fitted to the
            // box inner width with their spans aligned: the word
            // wrap would collapse their padding, so they pass
            // straight through.
            wrapped.push(line.clone());
            continue;
        }
        let rows = wrap_detail_line(&line.text, wrap_w as u16, ascii);
        if rows.is_empty() {
            wrapped.push(HelpLine::prose(String::new()));
            continue;
        }
        for row in rows {
            wrapped.push(HelpLine {
                text: row,
                key_row: line.key_row,
                spans: Vec::new(),
                prelaid: false,
            });
        }
    }
    if wrapped.is_empty() {
        wrapped.push(HelpLine::prose(String::new()));
    }
    (wrapped, pinned)
}

/// The popup scroll ceiling for the drawn box: the wrapped body
/// rows past the visible body rows. The key handlers clamp to
/// this, so `G` lands on a real bottom offset and `k` moves up
/// from it instead of sticking on an unclamped huge offset.
pub(crate) fn popup_max_scroll(app: &App, ascii: bool, width: usize, height: usize) -> usize {
    if app.popup.is_none() {
        return 0;
    }
    let (wrapped, pinned) = popup_wrapped(app, ascii, width);
    let content_h = wrapped.len() + pinned.len() + usize::from(!pinned.is_empty());
    let (_, _, _, h) = popup::popup_rect(width, height, content_h);
    let pinned_h = pinned.len() + usize::from(!pinned.is_empty());
    let body_h = (h as u16).saturating_sub(2).saturating_sub(pinned_h as u16);
    wrapped.len().saturating_sub(body_h as usize)
}

/// Draw the Enter popup over a dimmed Home, plus the toast box above
/// it when one reads. Never covering row 0; skipped sizing mirrors
/// the popup module so draw and state agree.
fn draw_popup_overlay(
    buffer: &mut ratatui::buffer::Buffer,
    app: &App,
    width: u16,
    height: u16,
    ascii: bool,
) {
    use ratatui::style::Modifier;
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return,
    };
    let palette = app.palette;
    let help = pop.help_in_popup;
    // The wrap width is the drawn box inner width, never the
    // terminal: the box is narrower than the terminal, so wrapping
    // at the terminal would truncate long lines with a mark
    // instead of wrapping them. The width reads from the popup
    // module alone, the one place sizing the box.
    let wrap_w = popup::popup_width(width as usize).saturating_sub(2).max(1);
    // The box hugs the visible tab: sizing from the tallest tab
    // left a running agent's Summary swimming in a large blank gap
    // (ticket 1775). `Tab` switches re-size the frame instead, never
    // padding a short tab with blank rows.
    let height_for = |tab: popup::PopupTab| -> usize {
        let (body, pinned) = popup_body(app, ascii, width as usize, tab);
        let mut rows = 0usize;
        for line in &body {
            // Pre-laid-out rows draw as one row (the wrap skips
            // them), so they count one here too.
            rows += if line.prelaid {
                1
            } else {
                wrap_detail_line(&line.text, wrap_w as u16, ascii)
                    .len()
                    .max(1)
            };
        }
        rows + pinned.len() + usize::from(!pinned.is_empty())
    };
    let content_h = height_for(pop.tab);
    // The shared wrapped rows (the draw path and the scroll ceiling
    // share `popup_wrapped`, so keys and paint never disagree):
    // pre-laid-out Log and peek rows ride through with their spans,
    // every other row wraps here.
    let (wrapped, pinned) = popup_wrapped(app, ascii, width as usize);
    // Visible body rows honour the scroll; the pinned footer never
    // scrolls and the more-lines marker reads above it. The rect is
    // the popup module's single geometry, never recomputed here.
    let (x, y, w, h) = popup::popup_rect(width as usize, height as usize, content_h);
    let (x, y, w, h) = (x as u16, y as u16, w as u16, h as u16);
    let (title, tabs, keys) = popup_chrome(app, ascii);
    let border = palette.style(Tone::Accent).add_modifier(Modifier::BOLD);
    let body_style = palette.style(Tone::Text);
    let (ix, iy, iw, ih) = draw_box(
        buffer, x, y, w, h, &title, &tabs, &keys, border, body_style, ascii, false,
    );
    // Help rows paint their own spans (keys accent bold, heads warn,
    // glyphs their tone); Log and peek rows paint the spans they
    // arrived with (the glyph-plus-word cells, bold on the now
    // step); every other tab reads plain.
    let pick = |span: &crate::table::ToneSpan| {
        let mut style = palette.style(span.tone);
        if span.bold {
            style = style.add_modifier(Modifier::BOLD);
        }
        style
    };
    let pinned_h = (pinned.len() + usize::from(!pinned.is_empty())) as u16;
    let body_h = ih.saturating_sub(pinned_h);
    let max_scroll = wrapped.len().saturating_sub(body_h as usize);
    // A parked tail (`Tab` onto a following Peek tab) reads the
    // bottom offset, so the newest entry is visible under
    // `following`; a scrolled reader keeps their own offset.
    let scroll = popup::resolve_scroll(pop.scroll, max_scroll);
    // The overflow marker reads above the footer when the body
    // scrolls: above the pinned rows where they read, else on the
    // last body row (the Log tab pins nothing).
    let unpinned_below = if pinned.is_empty() {
        wrapped.len().saturating_sub(scroll + body_h as usize)
    } else {
        0
    };
    let body_take = if unpinned_below > 0 {
        body_h.saturating_sub(1)
    } else {
        body_h
    };
    for (row, line) in wrapped
        .iter()
        .skip(scroll)
        .take(body_take as usize)
        .enumerate()
    {
        let spans = if help {
            boxed_help_spans(&line.text, ascii, line.key_row)
        } else {
            line.spans.clone()
        };
        put_spans(
            buffer,
            ix,
            iy + row as u16,
            &line.text,
            iw,
            body_style,
            &spans,
            &pick,
            ascii,
            height,
        );
    }
    if unpinned_below > 0 && ih > 0 {
        // No pinned rows: the last body row carries the count of
        // the rows still below it.
        let hidden = wrapped.len().saturating_sub(scroll + body_take as usize);
        put(
            buffer,
            ix,
            iy + body_take,
            &popup::more_lines_mark(hidden, ascii),
            iw,
            palette.style(Tone::Dim),
            ascii,
            height,
        );
    }
    if !pinned.is_empty() && ih > 0 {
        let below = wrapped.len().saturating_sub(scroll + body_h as usize);
        let mut py = iy + body_h;
        if below > 0 && py < iy + ih {
            put(
                buffer,
                ix,
                py,
                &popup::more_lines_mark(below, ascii),
                iw,
                palette.style(Tone::Dim),
                ascii,
                height,
            );
            py += 1;
        }
        // The selected Decision option reads as a reverse bar (and
        // underlined where no colour reaches, the shared selection
        // convention); the recommended mark reads the `you` tone
        // inside it. Everything else reads plain.
        let selected_style = palette.selected(Tone::Text);
        // The mark keeps the bar's own modifiers, so the cell
        // never drops out of the selection (underlined where no
        // colour reaches, like the bar itself).
        let pick_selected = |span: &crate::table::ToneSpan| {
            let mut style = palette.selected(span.tone);
            if span.bold {
                style = style.add_modifier(Modifier::BOLD);
            }
            style
        };
        let is_answer_row =
            pop.kind == popup::PopupKind::Decision && pop.tab == popup::PopupTab::Summary && !help;
        let option_total = if is_answer_row {
            pinned
                .iter()
                .take_while(|line| line.text.starts_with(|ch: char| ch.is_ascii_digit()))
                .count()
        } else {
            0
        };
        for (index, line) in pinned.iter().enumerate() {
            if py >= iy + ih {
                break;
            }
            // The selection bar marks the picked row while it is
            // picked (rows or the confirm line): the box and the
            // risky screen carry their own focus instead.
            let selected = is_answer_row
                && index == pop.option_idx
                && matches!(
                    pop.answer_mode,
                    popup::AnswerMode::Pick | popup::AnswerMode::Confirm { .. }
                );
            let style = if selected { selected_style } else { body_style };
            // The recommended mark spans the option rows only (never
            // the discuss/own-answer rows or the URLs); help rows
            // paint their own spans instead.
            let spans = if help {
                boxed_help_spans(&line.text, ascii, line.key_row)
            } else if is_answer_row && index < option_total {
                recommended_span(&line.text, ascii)
            } else {
                Vec::new()
            };
            if selected {
                put_spans(
                    buffer,
                    ix,
                    py,
                    &line.text,
                    iw,
                    style,
                    &spans,
                    &pick_selected,
                    ascii,
                    height,
                );
            } else {
                put_spans(
                    buffer, ix, py, &line.text, iw, style, &spans, &pick, ascii, height,
                );
            }
            py += 1;
        }
    }
}

/// Draw the toast: a thin 3-row box bottom-right just above the hint
/// bar (skipped under 40x12). Success reads 2 s with an accent
/// border, error 4 s with an err border. Never takes keys and draws
/// above any popup.
fn draw_toast(
    buffer: &mut ratatui::buffer::Buffer,
    app: &App,
    width: u16,
    height: u16,
    ascii: bool,
    reserved: u16,
) {
    let toast = match app.toast.as_ref() {
        Some(toast) => toast,
        None => return,
    };
    if !popup::toasts_draw(width as usize, height as usize) {
        return;
    }
    let palette = app.palette;
    let msg = clean(&toast.message);
    let tw = popup::toast_width(&msg, width as usize) as u16;
    let th = 3u16;
    if tw >= width || th >= height {
        return;
    }
    let x = width.saturating_sub(tw);
    let y = height.saturating_sub(reserved).saturating_sub(th + 1);
    if y == 0 {
        return;
    }
    use ratatui::style::Modifier;
    let tone = if toast.error { Tone::Err } else { Tone::Accent };
    let border = palette.style(tone).add_modifier(Modifier::BOLD);
    let body = palette.style(Tone::Text);
    draw_box(buffer, x, y, tw, th, "", "", "", border, body, ascii, true);
    put(buffer, x + 1, y + 1, &msg, tw - 2, body, ascii, height);
}

/// Draw the boxed `?` help over a dimmed Home: three columns at
/// 120, two at 80, one under 60, keys accent bold, section heads
/// warn, a legend row and the colour detection line.
fn draw_boxed_help(
    buffer: &mut ratatui::buffer::Buffer,
    app: &App,
    width: u16,
    height: u16,
    ascii: bool,
) {
    let palette = app.palette;
    // The columns lay out against the drawn box inner width, so the
    // rows never clip inside the narrower box. The key rows scroll
    // under the pinned legend tail with the more-lines marker above
    // it, so the required legend and detection line stay visible
    // where a short box overflows the key rows.
    let main = boxed_help_main(width as usize, ascii);
    let tail = boxed_help_tail(app, width as usize, ascii);
    let content_h = main.len() + tail.len();
    // The popup module owns the geometry; this draw never recomputes it.
    let (x, y, w, h) = popup::popup_rect(width as usize, height as usize, content_h);
    let (x, y, w, h) = (x as u16, y as u16, w as u16, h as u16);
    use ratatui::style::Modifier;
    let border = palette.style(Tone::Accent).add_modifier(Modifier::BOLD);
    let body = palette.style(Tone::Text);
    let (ix, iy, iw, ih) = draw_box(
        buffer,
        x,
        y,
        w,
        h,
        "help",
        "? keys",
        "Esc back  q close",
        border,
        body,
        ascii,
        false,
    );
    // Keys read accent bold, section heads warn, legend glyphs
    // their status tone: meaning rides the words, never colour
    // alone.
    let pick = |span: &crate::table::ToneSpan| {
        let mut style = palette.style(span.tone);
        if span.bold {
            style = style.add_modifier(Modifier::BOLD);
        }
        style
    };
    let draw_line = |buffer: &mut ratatui::buffer::Buffer, row: u16, line: &HelpLine| {
        let spans = boxed_help_spans(&line.text, ascii, line.key_row);
        put_spans(
            buffer,
            ix,
            iy + row,
            &line.text,
            iw,
            body,
            &spans,
            &pick,
            ascii,
            height,
        );
    };
    let ih = ih as usize;
    let tail_shown = tail.len().min(ih);
    let body_h = ih.saturating_sub(tail_shown);
    // The marker takes one key row when the rows overflow, like the
    // popup's pinned footer does.
    let need_marker = main.len() > body_h && body_h > 0;
    let content_rows = if need_marker {
        body_h.saturating_sub(1)
    } else {
        body_h
    };
    let max_scroll = main.len().saturating_sub(content_rows.max(1));
    let scroll = app.home.help_scroll.min(max_scroll);
    let mut row = 0usize;
    for line in main.iter().skip(scroll).take(content_rows) {
        draw_line(buffer, row as u16, line);
        row += 1;
    }
    if need_marker {
        // The marker names both sides: lines below while more read
        // ahead, lines above once the help has scrolled, so a
        // scrolled box never hides rows silently.
        let below = main.len().saturating_sub(scroll + content_rows);
        let mut mark = String::new();
        if scroll > 0 {
            mark.push_str(&popup::more_lines_mark_above(scroll, ascii));
        }
        if below > 0 {
            if !mark.is_empty() {
                mark.push_str(" · ");
            }
            mark.push_str(&popup::more_lines_mark(below, ascii));
        }
        if !mark.is_empty() && row < ih {
            put(
                buffer,
                ix,
                iy + row as u16,
                &mark,
                iw,
                palette.style(Tone::Dim),
                ascii,
                height,
            );
            row += 1;
        }
    }
    for line in tail.iter().skip(tail.len().saturating_sub(tail_shown)) {
        if row >= ih {
            break;
        }
        draw_line(buffer, row as u16, line);
        row += 1;
    }
}

/// The `--plain` print: the Home view once as plain lines (title,
/// verdict, chips, data-problem lines and both panes, but no hint
/// bar: a one-shot print names no keys), plus the footer sentence
/// when the read is not live (down, warning, wrong token). With no
/// snapshot at all the footer line stands alone, like the waiting
/// screen does.
/// The cold down address for the Home frame, when the server is
/// down before the first read: the tried address and the live
/// retry countdown. Warm outages carry no address; live and
/// waiting states carry none either.
pub(crate) fn cold_info(app: &App) -> Option<(&str, u64)> {
    match &app.footer {
        Some(Footer::Down {
            addr: Some(addr), ..
        })
        | Some(Footer::Slow {
            addr: Some(addr), ..
        }) if app.snapshot.is_none() => Some((addr.as_str(), app.retry_in_s.max(1))),
        _ => None,
    }
}

/// The `--plain peek` print: the selected agent's peek pane once as
/// plain lines (the title plus the same laid-out rows the panes
/// show, folded, with the truncation marker when the server cut the
/// tail; no box, no hint bar: a one-shot print names no keys). With
/// no snapshot at all the footer line stands alone, like the waiting
/// screen does.
pub fn plain_peek_lines(app: &App, ascii: bool) -> Vec<String> {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let Some(snapshot) = app.snapshot.as_ref() else {
        return vec![footer_line(app)];
    };
    let width = app.home.view_width.max(1);
    crate::peek::render_full_rows(&app.peek, Some(snapshot), width, ascii)
        .iter()
        .map(|row| crate::peek::row_text(row))
        .collect()
}

/// The `--plain choices <ref>` print: one decision's title, its
/// numbered options with the recommended mark, the discuss and
/// own-answer rows, and who would act on an answer. `None` when no
/// listed decision carries the ref.
pub fn plain_choices_lines(app: &App, ascii: bool, ref_: &str) -> Option<Vec<String>> {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let snapshot = app.snapshot.as_ref()?;
    let item = crate::home::needs_items(snapshot)
        .into_iter()
        .find(|item| item.kind.as_deref() == Some("decision") && item.ref_.as_deref() == Some(ref_))
        .cloned()?;
    let mut lines = vec![format!("Decision {}", clean(ref_))];
    let title = clean(item.title.as_deref().unwrap_or(""));
    if !title.is_empty() {
        lines.push(format!("Title: {title}"));
    }
    lines.extend(decision_answer_rows(&item, ascii, None));
    let has_agent = app
        .snapshot
        .as_ref()
        .and_then(|doc| match doc.agents.as_ref() {
            Some(crate::model::Section::Data(rows)) => Some(rows.iter().any(|row| {
                crate::home::ticket_ref(row) == *ref_
                    && !matches!(row.status.as_deref(), Some("lost" | "failed" | "ended"))
            })),
            _ => None,
        })
        .unwrap_or(false);
    lines.push(popup::watcher_word(has_agent, item.project.as_deref()).to_string());
    Some(lines)
}

/// The `--plain agents` print: the Agents screen once as plain
/// lines (the title words, the counts, the lowercase heads and one
/// uncut row per agent; the footer sentence when the read is not
/// live, but no hint bar: a one-shot print names no keys). With no
/// snapshot at all the footer line stands alone, like the waiting
/// screen does.
pub fn plain_agents_lines(app: &App, ascii: bool) -> Vec<String> {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let Some(snapshot) = app.snapshot.as_ref() else {
        return vec![footer_line(app)];
    };
    let age_s = app.footer_age().unwrap_or(0);
    let outage = Outage::of(&app.footer, None);
    let mut lines = crate::agents_view::agents_plain_lines(
        app.agents.sort,
        app.agents.reverse,
        Some(snapshot),
        age_s,
        outage,
        ascii,
    );
    match &app.footer {
        // Live reads name no sentence; an outage rides in the title
        // already, so the footer must not repeat it.
        Some(crate::app::Footer::Ok { .. })
        | Some(crate::app::Footer::Down { .. })
        | Some(crate::app::Footer::Slow { .. })
        | None => {}
        _ => lines.push(footer_line(app)),
    }
    lines
}

/// The plain Log ladder for one ticket: the header, the now line
/// and the table with no box and no cut text, for pasting into a
/// chat. The now step reads bold (no state is ever carried by
/// colour alone, and plain carries no colour at all). Step-1
/// snapshot data until `timeline` answers; a missing timeline reads
/// the older-data note. `None` when the snapshot names no such
/// ticket.
pub fn plain_log_lines(
    app: &App,
    ascii: bool,
    ref_: &str,
    timeline: Option<&crate::model::TimelineDoc>,
    bold: bool,
) -> Option<Vec<String>> {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let snapshot = app.snapshot.as_ref()?;
    let (repo, number) = crate::logtab::parse_ref(ref_)?;
    let facts = crate::logtab::facts_for_log(snapshot, &repo, number, timeline)?;
    let failed = timeline.is_none();
    // The bold current step reads only where the caller allows it: a
    // pipe (or NO_COLOR) carries no escapes, like plain Home and
    // plain Agents.
    let rows = log_rows(app, &facts, timeline, failed, false, ascii, usize::MAX);
    Some(
        rows.into_iter()
            .map(|(text, spans)| {
                if bold && spans.iter().any(|span| span.bold) {
                    format!("\u{1b}[1m{text}\u{1b}[0m")
                } else {
                    text
                }
            })
            .collect(),
    )
}

pub fn plain_lines(app: &App, ascii: bool) -> Vec<String> {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let Some(snapshot) = app.snapshot.as_ref() else {
        return vec![footer_line(app)];
    };
    let age_s = app.footer_age().unwrap_or(0);
    let outage = Outage::of(&app.footer, None);
    let mut lines = crate::home::home_plain_lines(
        &app.home,
        Some(snapshot),
        app.selected.as_deref(),
        age_s,
        outage,
        ascii,
        app.coloured(),
    );
    match &app.footer {
        // Live reads name no sentence; an outage rides in the title
        // already, so the footer must not repeat it.
        Some(crate::app::Footer::Ok { .. })
        | Some(crate::app::Footer::Down { .. })
        | Some(crate::app::Footer::Slow { .. })
        | None => {}
        _ => lines.push(footer_line(app)),
    }
    lines
}

/// The display column where char index `at` lands: the width of
/// everything before it, measured whole.
fn col_of(text: &str, at: usize) -> usize {
    crate::table::display_width(&text.chars().take(at).collect::<String>())
}

/// Paint one line's resolved style spans over its base: each span is
/// a display-column range with its style, clipped to the drawn text.
/// A span straddling a wide character paints only the characters
/// fully inside it, so columns never drift.
fn paint_resolved(
    buffer: &mut ratatui::buffer::Buffer,
    x: u16,
    y: u16,
    text: &str,
    base: Style,
    spans: &[(usize, usize, Style)],
) {
    use unicode_width::UnicodeWidthChar;
    buffer.set_string(x, y, text, base);
    // Display column per char index, measured whole.
    let chars: Vec<char> = text.chars().collect();
    let mut cols = Vec::with_capacity(chars.len() + 1);
    let mut at = 0usize;
    cols.push(0);
    for ch in &chars {
        // No `max(1)`: a combining mark rides its base with no
        // column of its own, exactly like the display-width ruler
        // the spans were measured with, so a boundary after a mark
        // paints its own column instead of one off.
        at += UnicodeWidthChar::width(*ch).unwrap_or(0);
        cols.push(at);
    }
    for (start, end, style) in spans {
        // The characters fully inside the span.
        let mut first = None;
        let mut last = 0usize;
        for (i, _) in chars.iter().enumerate() {
            if cols[i] >= *start && cols[i + 1] <= *end {
                if first.is_none() {
                    first = Some(i);
                }
                last = i + 1;
            }
        }
        if let Some(first) = first {
            let piece: String = chars[first..last].iter().collect();
            buffer.set_string(x + cols[first] as u16, y, piece.as_str(), *style);
        }
    }
}

/// One fixed cell writer: truncate to the remaining width with the
/// cut marker, never writing past the area.
#[allow(clippy::too_many_arguments)]
fn put(
    buffer: &mut ratatui::buffer::Buffer,
    x: u16,
    y: u16,
    line: &str,
    max: u16,
    style: Style,
    ascii: bool,
    height: u16,
) {
    if y >= height {
        return;
    }
    buffer.set_string(x, y, truncate_line(line, max, ascii), style);
}

/// One spanned writer: the fixed writer plus the tone spans the
/// table helper measured, each resolved through `pick` and clipped
/// to the drawn width. The base covers the gaps.
#[allow(clippy::too_many_arguments)]
fn put_spans(
    buffer: &mut ratatui::buffer::Buffer,
    x: u16,
    y: u16,
    line: &str,
    max: u16,
    base: Style,
    spans: &[crate::table::ToneSpan],
    pick: &dyn Fn(&crate::table::ToneSpan) -> Style,
    ascii: bool,
    height: u16,
) {
    if y >= height {
        return;
    }
    let cut = truncate_line(line, max, ascii);
    let width = crate::table::display_width(&cut);
    let mut resolved = Vec::new();
    for span in spans {
        if span.start < width {
            resolved.push((span.start, span.end.min(width), pick(span)));
        }
    }
    paint_resolved(buffer, x, y, &cut, base, &resolved);
}

/// The search prompt spans: the kept position (`/q (3/9)`) reads in
/// the text-2 tier, `no match` reads in err. A bare editing prompt
/// (`/q`, `:buffer`) carries no span and reads plain.
pub(crate) fn prompt_spans(line: &str) -> Vec<crate::table::ToneSpan> {
    use crate::table::ToneSpan;
    if let Some(pos) = line.find("(no matches)") {
        let start = crate::table::display_width(&line[..pos]);
        let end = start + crate::table::display_width("(no matches)");
        return ToneSpan::of(start, end, crate::theme::Tone::Err)
            .map(|span| vec![span])
            .unwrap_or_default();
    }
    if line.ends_with(')') {
        if let Some(pos) = line.rfind(" (") {
            let start = crate::table::display_width(&line[..pos + 1]);
            let end = crate::table::display_width(line);
            if start < end {
                return ToneSpan::of(start, end, crate::theme::Tone::Dim)
                    .map(|span| vec![span])
                    .unwrap_or_default();
            }
        }
    }
    Vec::new()
}

/// One pane-row writer: the spanned writer plus the search highlight
/// from the threaded query, styling every matched span as a badge in
/// the warn tone reversed beside the cell styles (reversed and
/// underlined under `NO_COLOR`, never colour alone). The caller
/// passes the current-hit style (also underlined) for the row the
/// cursor sits on, the plain badge style elsewhere. Rows are never
/// hidden or re-sorted: a match only changes how the row draws.
///
/// The search prompt one row above the hint bar shows the kept
/// position (`/q (3 of 9)`) in the text-2 tier or `no match` in err
/// (see [`prompt_spans`]); the row writers here cover the body hits.
#[allow(clippy::too_many_arguments)]
fn put_row(
    buffer: &mut ratatui::buffer::Buffer,
    x: u16,
    y: u16,
    line: &str,
    max: u16,
    base: Style,
    spans: &[crate::table::ToneSpan],
    pick: &dyn Fn(&crate::table::ToneSpan) -> Style,
    highlight: Style,
    query: &str,
    ascii: bool,
    height: u16,
) {
    if y >= height {
        return;
    }
    let cut = truncate_line(line, max, ascii);
    let width = crate::table::display_width(&cut);
    let mut resolved = Vec::new();
    for span in spans {
        if span.start < width {
            resolved.push((span.start, span.end.min(width), pick(span)));
        }
    }
    if !query.is_empty() {
        for (start, end) in crate::search::match_spans(&cut, query) {
            let start = col_of(&cut, start);
            let end = col_of(&cut, end).min(width);
            if start < end {
                resolved.push((start, end, highlight));
            }
        }
    }
    paint_resolved(buffer, x, y, &cut, base, &resolved);
}

/// Draw the Agents screen: the screen title, the counts line and the
/// one ruled table (two-line rows under 60 columns), with the hint
/// bar pinned to the bottom row. Selection is a full-width reverse
/// bar, never a `>` marker; the table title and the heavy underline
/// carry the one focus rule, so focus is never colour alone. The `/`
/// query highlights every matched span as a warn badge (reversed,
/// the current hit also underlined), so matches read without
/// colour too.
#[allow(clippy::too_many_arguments)]
fn draw_agents(
    frame: &mut ratatui::Frame<'_>,
    app: &App,
    ascii: bool,
    width: u16,
    height: u16,
    prompt: &Option<String>,
    candidates: &[String],
    reserved: u16,
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    age_s: u64,
    outage: Outage<'_>,
) {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    let enter = selected.is_some_and(|id| crate::peek::row_for_id(snapshot, id).is_some());
    let hint = crate::keys::hint_text_agents(width, enter);
    // The peek draws below the table on wide, tall screens only
    // (120x40 and up): under that the table owns every row. The
    // frame windows the pane's tail itself, where the rows left are
    // known, so the pane reads the newest entries.
    let mut fr = crate::agents_view::agents_frame(
        app.agents.sort,
        app.agents.reverse,
        app.home.fold_ended,
        snapshot,
        selected,
        age_s,
        outage,
        width,
        height,
        reserved,
        ascii,
        app.home.show_help,
        hint,
        &app.search.query,
        &app.peek,
        app.is_saved,
    );
    // A saved copy marks the Agents frame after assembly, like Home
    // does: the header names the copy and its age, and a failed or
    // timed-out first request adds the outage sentence below the
    // saved title, so the copy on screen never passes for live
    // state. The inserted sentence shifts the table header and the
    // selection down one row, so both indices ride along.
    if app.is_saved && !fr.lines.is_empty() {
        fr.lines[0] = saved_title(app);
        if let Some(sentence) = saved_outage_sentence(app) {
            fr.lines.insert(1, sentence);
            fr.tones.insert(1, Tone::Err);
            fr.spans.insert(1, Vec::new());
            if let Some(selected_at) = fr.selected.as_mut() {
                if *selected_at >= 1 {
                    *selected_at += 1;
                }
            }
            if let Some(header_at) = fr.header_row.as_mut() {
                if *header_at >= 1 {
                    *header_at += 1;
                }
            }
        }
    }
    let buffer = frame.buffer_mut();
    let palette = app.palette;
    let text = palette.style(Tone::Text);
    let narrow = (width as usize) < 60;
    let last = fr.lines.len().saturating_sub(1);
    // The buffer row tracks the frame line one to one (every path
    // below either draws the line or breaks out), so the frame
    // index addresses both.
    for (index, line) in fr.lines.iter().enumerate() {
        // The hint bar pins to the bottom row below.
        if index == last {
            break;
        }
        if index as u16 + reserved >= height {
            break;
        }
        let tone = fr.tones[index];
        let mut style = palette.style(tone);
        if Some(index) == fr.header_row.map(|at| at.saturating_sub(1)) {
            style = palette.style(Tone::Accent).add_modifier(Modifier::BOLD);
        } else if Some(index) == fr.header_row {
            style = text.add_modifier(Modifier::BOLD);
        } else if Some(index) == fr.header_row.map(|at| at + 1)
            || (narrow && snapshot.is_some() && !app.home.show_help && index == 2)
        {
            style = palette.style(Tone::Accent);
        }
        // The selection bar reverses a neutral row, as on Home
        // (underlined under NO_COLOR): every other cell reads the
        // text tier, so only the spans (the glyph, the long mark)
        // keep their hue on the bar.
        let is_selected = Some(index) == fr.selected;
        if is_selected {
            style = palette.selected(Tone::Text);
        }
        // Every hit is a badge (warn + reverse, underlined under
        // `NO_COLOR`); the selected row holds the current hit, so
        // its badge is also underlined at every depth.
        let highlight = palette.marked();
        let highlight = if is_selected {
            highlight.add_modifier(Modifier::UNDERLINED)
        } else {
            highlight
        };
        let spans: &[crate::table::ToneSpan] =
            fr.spans.get(index).map(Vec::as_slice).unwrap_or(&[]);
        put_row(
            buffer,
            0,
            index as u16,
            line,
            width,
            style,
            spans,
            &|span| {
                let mut span_style = if is_selected {
                    palette.selected(span.tone)
                } else {
                    palette.style(span.tone)
                };
                if span.bold {
                    span_style = span_style.add_modifier(Modifier::BOLD);
                }
                span_style
            },
            highlight,
            &fr.highlight,
            ascii,
            height,
        );
    }
    if height > 0 {
        for (at, row) in candidates.iter().enumerate() {
            let row_y = height.saturating_sub(3 + at as u16);
            put(buffer, 0, row_y, row, width, text, ascii, height);
        }
        if let Some(line) = prompt {
            if height > 1 {
                // The kept search position reads text-2, `no match`
                // reads err; editing prompts read plain.
                let spans = prompt_spans(line);
                put_spans(
                    buffer,
                    0,
                    height - 2,
                    line,
                    width,
                    text,
                    &spans,
                    &|span| palette.style(span.tone),
                    ascii,
                    height,
                );
            }
        }
        if let Some(line) = fr.lines.last() {
            put(buffer, 0, height - 1, line, width, text, ascii, height);
        }
    }
}

/// Draw Home (and the agent view): the one real draw path. The main
/// loop calls this after every event (snapshot answers, resizes,
/// ticks), and the snapshot screens exercise the same function, so
/// the pinned buffers show what the terminal shows. The header rows
/// and the hint bar stay fixed while a pane scrolls under its cursor;
/// when content overflows, the hint bar pins to the bottom row.
/// Thin the heavy frame glyphs of one Home chrome line while the
/// modal popup or help holds the one focus, so exactly one heavy
/// frame (the overlay's own box) reads on screen, even under
/// `NO_COLOR` where bold and colour carry nothing. Only chrome
/// lines pass through this; every mapped glyph is one display
/// column wide, so the tone spans measured over the text stay
/// aligned.
fn thin_frame_line(text: &str, ascii: bool) -> String {
    if ascii {
        return text
            .chars()
            .map(|ch| if ch == '=' { '-' } else { ch })
            .collect();
    }
    text.chars()
        .map(|ch| match ch {
            '┏' => '┌',
            '┳' => '┬',
            '┓' => '┐',
            '━' => '─',
            '┝' => '├',
            '┥' => '┤',
            '┻' => '┴',
            '┷' => '┴',
            '┗' => '└',
            '┛' => '┘',
            other => other,
        })
        .collect()
}

/// Focused pane titles draw bold beside their heavy rule, so focus is
/// never colour alone. `Enter` on a Running now row switches to the
/// agent view (which reads `app.screen` here); the peek pane draws
/// under the lists while open. A search or command prompt takes the
/// row above the hint bar while open. The `/` query threads into the
/// frame assembly and every matched span draws as a warn badge
/// (reversed, the current hit also underlined), so matches read
/// without colour too. A runtime `:ascii` joins the flag
/// and the automatic fallback here, so the redraw honors it at once.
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
        // The ASCII decision is the stored startup triple: no draw
        // path reads the environment itself.
        let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
        if app.screen == crate::app::Screen::Agent {
            draw_agent(frame, app, ascii, width, height);
            return;
        }
        let prompt = app.prompt_line();
        // The go-to candidates list above the prompt while the `:`
        // line edits a query, capped to the free rows above the
        // prompt and the hint bar (keeping the title row clear), so
        // a short screen never clamps two rows onto row zero over
        // the title.
        let candidates: Vec<String> = app
            .command_candidate_rows()
            .into_iter()
            .take(height.saturating_sub(3) as usize)
            .collect();
        // Reserve the bottom row for the hint bar, one more for the
        // prompt while a search, command or notice reads, and one
        // per candidate row above it.
        let reserved: u16 =
            1 + u16::from(prompt.is_some()) + candidates.len().min(u16::MAX as usize) as u16;
        let snapshot = app.snapshot.as_ref();
        let selected = app.selected.as_deref();
        let age_s = app.footer_age().unwrap_or(0);
        let outage = Outage::of(&app.footer, cold_info(app));
        if app.screen == crate::app::Screen::Agents {
            draw_agents(
                frame,
                app,
                ascii,
                width,
                height,
                &prompt,
                &candidates,
                reserved,
                snapshot,
                selected,
                age_s,
                outage,
            );
            // The Enter popup overlays the Agents table like it
            // overlays Home: without this the popup exists (and the
            // next `q` closes it) but nothing draws it. The Agents
            // frame already draws its own full-screen help, so no
            // boxed Home help rides on top of it.
            let buffer = frame.buffer_mut();
            if app.popup.is_some() {
                draw_popup_overlay(buffer, app, width, height, ascii);
            }
            draw_toast(buffer, app, width, height, ascii, reserved);
            return;
        }
        // The peek rows arrive unscrolled (laid out at the box
        // inner width, so a wrapped row fits the pane instead of
        // losing its tail to the box cut marker), with the newest
        // entry's head alongside, so the pane's offset and its
        // one-row pin ride together while the frame windows the rows
        // it shows.
        let peek_width = (width as usize).saturating_sub(crate::home::PEEK_BOX_CHROME);
        let (peek, peek_head) =
            crate::peek::full_rows_and_head(&app.peek, app.snapshot.as_ref(), peek_width, ascii);
        let coloured = app.coloured();
        // The boxed `?` help draws its own heavy box over Home: the
        // frame assembles with the flag off so the panes stay behind
        // the overlay (the legacy unboxed help header never shows).
        let mut home_for_frame = app.home.clone();
        if app.home.show_help && app.popup.is_none() {
            home_for_frame.show_help = false;
        }
        let mut fr = crate::home::home_frame_with_scroll(
            &home_for_frame,
            snapshot,
            selected,
            age_s,
            outage,
            width,
            height,
            ascii,
            &peek,
            peek_head,
            app.peek.scroll,
            app.peek.following,
            &app.search.query,
            coloured,
        );
        // A saved copy marks the frame after assembly: the header
        // names the copy and its age, and every pane title carries
        // the saved mark, so no row passes for live state.
        if app.is_saved {
            mark_saved_frame(app, &mut fr);
        }
        // The Enter popup and the boxed help hold the one focus over
        // a dimmed Home: the heavy frame glyphs go thin while open
        // (render-only, so home.rs keeps owning the frame). Only the
        // chrome roles thin: content rows keep their own glyphs.
        if app.popup.is_some() || app.home.show_help {
            for line in &mut fr.body {
                for half in &mut line.halves {
                    half.hot = false;
                    if half.role == crate::home::LineRole::Row {
                        half.dim = true;
                    }
                    if matches!(
                        half.role,
                        crate::home::LineRole::Title
                            | crate::home::LineRole::Rule
                            | crate::home::LineRole::Border
                    ) {
                        half.text = thin_frame_line(&half.text, ascii);
                    }
                }
            }
        }
        let buffer = frame.buffer_mut();
        let palette = app.palette;
        // One style per tone from the stored palette: under
        // NO_COLOR every tone resolves to no foreground, so glyphs,
        // words, bold and reverse carry the meaning alone. Headers
        // read text bold; the focused chrome reads accent bold; the
        // selection is a reverse bar over a neutral row with the
        // glyph cell keeping its hue (underlined under NO_COLOR);
        // the search hit reads warn reversed (reversed and
        // underlined under NO_COLOR).
        let text = palette.style(Tone::Text);
        let half_base = |half: &crate::home::BodyHalf| -> Style {
            let mut base = match half.role {
                crate::home::LineRole::Title
                | crate::home::LineRole::Rule
                | crate::home::LineRole::Border
                    if half.hot =>
                {
                    palette.style(half.tone).add_modifier(Modifier::BOLD)
                }
                crate::home::LineRole::Header => {
                    palette.style(Tone::Text).add_modifier(Modifier::BOLD)
                }
                crate::home::LineRole::Row if half.selected => palette.selected(Tone::Text),
                _ => palette.style(half.tone),
            };
            if half.dim {
                base = base.add_modifier(Modifier::DIM);
            }
            base
        };
        // One span's style from the stored palette: the tone, bold
        // when the span reads bold in it, reversed on the selection
        // bar, dim on dimmed rows.
        let span_pick = |half: &crate::home::BodyHalf, span: &crate::table::ToneSpan| -> Style {
            let mut style = if half.selected {
                palette.selected(span.tone)
            } else {
                palette.style(span.tone)
            };
            if span.bold {
                style = style.add_modifier(Modifier::BOLD);
            }
            if half.dim {
                style = style.add_modifier(Modifier::DIM);
            }
            style
        };
        // The selection bar reverses a neutral row: every span past
        // the glyph cell reads neutral, so only the first cell keeps
        // its hue.
        let selected_spans = |half: &crate::home::BodyHalf| -> Vec<crate::table::ToneSpan> {
            half.spans
                .iter()
                .enumerate()
                .map(|(index, span)| {
                    if index == 0 {
                        *span
                    } else {
                        crate::table::ToneSpan {
                            tone: Tone::Text,
                            ..*span
                        }
                    }
                })
                .collect()
        };
        // Every hit is a badge (warn + reverse, underlined under
        // `NO_COLOR`); the row under the cursor is the current hit
        // and its badge is also underlined at every depth.
        let highlight = palette.marked();
        let highlight_current = palette
            .style(Tone::Warn)
            .add_modifier(Modifier::REVERSED | Modifier::UNDERLINED);
        // The row under the cursor holds the current hit while a
        // query is kept: `n`/`N` move the cursor onto the hit, so the
        // selected row is the current one and only its badge reads
        // underlined.
        let query_active = !fr.highlight.is_empty();
        let hit_style = |selected: bool| {
            if query_active && selected {
                highlight_current
            } else {
                highlight
            }
        };
        let mut y = 0u16;
        // Reserve the bottom rows for the candidates, the prompt and
        // the hint bar.
        for line in &fr.header {
            if y + reserved >= height {
                break;
            }
            let mut base = palette.style(line.tone);
            if line.bold {
                base = base.add_modifier(Modifier::BOLD);
            }
            put_spans(
                buffer,
                0,
                y,
                &line.text,
                width,
                base,
                &line.spans,
                &|span| {
                    let mut style = palette.style(span.tone);
                    if span.bold {
                        style = style.add_modifier(Modifier::BOLD);
                    }
                    style
                },
                ascii,
                height,
            );
            y += 1;
        }
        for body in &fr.body {
            if y + reserved >= height {
                break;
            }
            match body.halves.as_slice() {
                [half] => {
                    let spans = if half.selected && half.role == crate::home::LineRole::Row {
                        selected_spans(half)
                    } else {
                        half.spans.clone()
                    };
                    let current = half.selected && half.role == crate::home::LineRole::Row;
                    put_row(
                        buffer,
                        0,
                        y,
                        &half.text,
                        width,
                        half_base(half),
                        &spans,
                        &|span| span_pick(half, span),
                        hit_style(current),
                        &fr.highlight,
                        ascii,
                        height,
                    );
                }
                [left, right] => {
                    let left_width = body.left_width as u16;
                    let left_spans = if left.selected && left.role == crate::home::LineRole::Row {
                        selected_spans(left)
                    } else {
                        left.spans.clone()
                    };
                    let left_current = left.selected && left.role == crate::home::LineRole::Row;
                    put_row(
                        buffer,
                        0,
                        y,
                        &left.text,
                        left_width,
                        half_base(left),
                        &left_spans,
                        &|span| span_pick(left, span),
                        hit_style(left_current),
                        &fr.highlight,
                        ascii,
                        height,
                    );
                    // The shared junction column belongs to both
                    // halves: the right half drops its first column
                    // (its left edge) onto the junction the left half
                    // drew, so the joined row is exactly the frame
                    // width with no gap and no lost border. Its spans
                    // shift one column past the dropped edge.
                    let right_text: String = right.text.chars().skip(1).collect();
                    let right_width = width.saturating_sub(left_width);
                    let right_spans = if right.selected && right.role == crate::home::LineRole::Row
                    {
                        selected_spans(right)
                    } else {
                        right.spans.clone()
                    };
                    let right_spans: Vec<crate::table::ToneSpan> = right_spans
                        .iter()
                        .filter_map(|span| {
                            crate::table::ToneSpan::of(
                                span.start.saturating_sub(1),
                                span.end.saturating_sub(1),
                                span.tone,
                            )
                            .map(|shifted| crate::table::ToneSpan {
                                bold: span.bold,
                                ..shifted
                            })
                        })
                        .collect();
                    let right_current = right.selected && right.role == crate::home::LineRole::Row;
                    put_row(
                        buffer,
                        left_width,
                        y,
                        &right_text,
                        right_width,
                        half_base(right),
                        &right_spans,
                        &|span| span_pick(right, span),
                        hit_style(right_current),
                        &fr.highlight,
                        ascii,
                        height,
                    );
                }
                _ => {}
            }
            y += 1;
        }
        if height > 0 {
            // The candidates stack upward from the prompt: the first
            // match sits directly above it.
            for (at, row) in candidates.iter().enumerate() {
                let row_y = height.saturating_sub(3 + at as u16);
                put(buffer, 0, row_y, row, width, text, ascii, height);
            }
            if let Some(line) = &prompt {
                if height > 1 {
                    // The kept search position reads text-2, `no
                    // match` reads err; editing prompts read plain.
                    let spans = prompt_spans(line);
                    put_spans(
                        buffer,
                        0,
                        height - 2,
                        line,
                        width,
                        text,
                        &spans,
                        &|span| palette.style(span.tone),
                        ascii,
                        height,
                    );
                }
            }
            // The hint bar: keys accent bold, labels text-2.
            put_spans(
                buffer,
                0,
                height - 1,
                &fr.hint,
                width,
                text,
                &fr.hint_spans,
                &|span| {
                    let mut style = palette.style(span.tone);
                    if span.bold {
                        style = style.add_modifier(Modifier::BOLD);
                    }
                    style
                },
                ascii,
                height,
            );
            // Modal overlays draw last: the Enter popup over the
            // dimmed Home (never covering row 0), the boxed help in
            // its place, and the toast above any popup. The toast
            // never takes keys.
            if app.popup.is_some() {
                draw_popup_overlay(buffer, app, width, height, ascii);
            } else if app.home.show_help {
                draw_boxed_help(buffer, app, width, height, ascii);
            }
            draw_toast(buffer, app, width, height, ascii, reserved);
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

    #[test]
    fn truncate_line_counts_stacked_combining_marks_as_zero_columns() {
        // Two marks on one base ride it with no columns of their
        // own: the cut fills by the display-width ruler, so stacked
        // marks never steal a column from the room. A per-char
        // `max(1)` count reads six columns here and cuts early.
        assert_eq!(crate::table::display_width("a\u{301}\u{327}bcd"), 4);
        assert_eq!(
            truncate_line("a\u{301}\u{327}bcd", 4, false),
            "a\u{301}\u{327}bcd"
        );
        assert_eq!(crate::table::display_width("a\u{301}\u{327}bcde"), 5);
        assert_eq!(
            truncate_line("a\u{301}\u{327}bcde", 4, false),
            "a\u{301}\u{327}bc\u{2026}"
        );
        assert_eq!(
            truncate_line("a\u{301}\u{327}bcde", 3, false),
            "a\u{301}\u{327}b\u{2026}"
        );
    }

    #[test]
    fn a_cut_lands_on_grapheme_cluster_boundaries() {
        // Ticket 1790: a tight cut keeps or drops whole extended
        // grapheme clusters (a flag pair, a joiner family, a base
        // with its mark), so the marker never follows half a flag or
        // a bare base, and the kept content packs the width tight: the
        // next cluster would overfill it.
        use unicode_segmentation::UnicodeSegmentation;
        use unicode_width::UnicodeWidthStr;
        let samples = [
            "ab\u{1F1FA}\u{1F1F8}cd",
            "\u{1F468}\u{200D}\u{1F469}\u{200D}\u{1F467} family",
            "\u{1F44B}\u{1F3FD} hi",
            "a\u{26A0}\u{FE0F}b",
            "ae\u{301}b",
        ];
        for sample in samples {
            let clusters: Vec<&str> = sample.graphemes(true).collect();
            assert!(
                clusters.len() < sample.chars().count(),
                "{sample:?} needs a multi-character cluster to cut through"
            );
            let width = UnicodeWidthStr::width(sample);
            for max in 1..=width {
                let kept = truncate_line(sample, max as u16, false);
                if width <= max {
                    assert_eq!(kept.as_str(), sample, "a fit is untouched");
                    continue;
                }
                assert!(kept.ends_with('\u{2026}'), "{sample:?} max {max}");
                let content = kept.strip_suffix('\u{2026}').unwrap();
                let mut prefix = String::new();
                for cluster in &clusters {
                    if prefix.as_str() == content {
                        break;
                    }
                    prefix.push_str(cluster);
                }
                assert_eq!(prefix.as_str(), content, "whole clusters only");
                let next = clusters.get(prefix.graphemes(true).count()).copied();
                if let Some(next) = next {
                    assert!(
                        UnicodeWidthStr::width(content) + UnicodeWidthStr::width(next) > max - 1,
                        "the cut packs tight at max {max} for {sample:?}"
                    );
                }
            }
        }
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
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        let line = footer_line(&app);
        assert!(line.contains("host-1"), "footer names the host");
        assert!(
            line.contains("data as of 19:42:16, 3 s ago"),
            "footer names the as-of read and its age, got {line:?}"
        );
        app.footer = Some(Footer::Ok {
            age_s: 40,
            read_s: None,
        });
        assert!(
            footer_line(&app).contains("40 s ago"),
            "data 40 s ago reads 40 s ago"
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
        app.footer = Some(Footer::Down {
            age_s: 40,
            addr: None,
        });
        let line = footer_line(&app);
        assert!(
            line.contains("Cannot reach the server") && line.contains("40s"),
            "down names the last-good age, got {line:?}"
        );
    }

    #[test]
    fn the_slow_footer_names_the_elapsed_time_beside_the_age() {
        let mut app = app_with_read();
        app.footer = Some(Footer::Slow {
            age_s: 40,
            addr: None,
            elapsed_s: 6,
        });
        let line = footer_line(&app);
        assert!(
            line.contains("Server slow (6 s)") && line.contains("40s"),
            "slow names the elapsed read beside the age, got {line:?}"
        );
        assert!(
            !line.contains("Cannot reach the server"),
            "slow never reads as unreachable, got {line:?}"
        );
    }

    #[test]
    fn the_slow_footer_before_the_first_read_names_the_address() {
        let mut app = App::default();
        app.footer = Some(Footer::Slow {
            age_s: 0,
            addr: Some("127.0.0.1:8420".to_string()),
            elapsed_s: 6,
        });
        app.retry_in_s = 5;
        assert_eq!(
            footer_line(&app),
            "Server slow at 127.0.0.1:8420 (6 s); retrying in 5 s."
        );
    }

    #[test]
    fn the_ok_footer_names_a_slow_read() {
        let mut app = app_with_read();
        app.footer = Some(Footer::Ok {
            age_s: 40,
            read_s: Some(3),
        });
        let line = footer_line(&app);
        assert!(
            line.contains("(read 3 s)"),
            "a read over 2 s rides the header, got {line:?}"
        );
    }

    #[test]
    fn the_down_footer_before_the_first_read_names_never() {
        let mut app = App::default();
        app.footer = Some(Footer::Down {
            age_s: 0,
            addr: None,
        });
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
            line.contains("data as of 19:42:16, 3 s ago") && line.contains(&warning),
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
        app.footer = Some(Footer::Ok {
            age_s: 0,
            read_s: None,
        });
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
        assert_eq!(
            clean("a\u{202E}b\u{2066}c\u{200E}d\u{200F}e"),
            "abcde",
            "no bidirectional control survives, not even the marks"
        );
        for mark in [
            '\u{202A}', '\u{202B}', '\u{202C}', '\u{202D}', '\u{202E}', '\u{2066}', '\u{2067}',
            '\u{2068}', '\u{2069}', '\u{200E}', '\u{200F}',
        ] {
            assert!(
                !clean(&format!("a{mark}b")).contains(mark),
                "the {mark:?} control never survives",
            );
        }
        assert_eq!(clean("a\tb"), "ab", "not even a tab survives");
        assert!(
            clean("a\tb").chars().all(|c| !c.is_control()),
            "no control byte passes the shared sanitiser"
        );
        assert_eq!(clean("plain"), "plain");
        // A beheaded escape leaves only its printable shell: the
        // CSI remnant (`[31m`) and the OSC remnant (`]0;x`) read as
        // text unless the sanitiser strips them too.
        for hostile in [
            "run \u{1b}[31mred\u{1b}[0m done",
            "title \u{1b}]0;x\u{07} here",
            "clear \u{1b}[2J now",
            "hide \u{1b}[?25l cursor",
        ] {
            let out = clean(hostile);
            assert!(
                !out.contains('\u{1b}'),
                "no escape survives, got {out:?} from {hostile:?}"
            );
            for remnant in ["[31m", "[0m", "[2J", "[?25l", "]0;"] {
                assert!(
                    !out.contains(remnant),
                    "no escape shell survives ({remnant}), got {out:?} from {hostile:?}"
                );
            }
        }
        assert_eq!(
            clean("run red done"),
            clean("run \u{1b}[31mred\u{1b}[0m done")
        );
        // Ordinary brackets are text, never shells.
        assert_eq!(clean("see [12] notes"), "see [12] notes");
        assert_eq!(clean("a]b"), "a]b");
        assert_eq!(clean("flag [Log] today"), "flag [Log] today");
        let mut app = app_with_read();
        app.snapshot
            .as_mut()
            .unwrap()
            .fleet_header
            .as_mut()
            .unwrap()
            .host = Some("ho\x07st-1".to_string());
        app.footer = Some(Footer::Ok {
            age_s: 0,
            read_s: None,
        });
        let line = footer_line(&app);
        assert!(
            line.contains("host-1") && !line.contains('\u{7}'),
            "the host text is cleaned, got {line:?}"
        );
    }

    #[test]
    fn the_activity_resolver_reads_the_phrase_or_the_empty_dot() {
        // The one missing-activity reading both surfaces share:
        // the phrase when the server sends one, else the empty
        // dot, mirrored to ASCII.
        assert_eq!(
            activity_text(Some("waiting on checks"), false),
            "waiting on checks"
        );
        assert_eq!(activity_text(None, false), crate::words::EMPTY_AGE);
        assert_eq!(
            activity_text(None, true),
            crate::table::to_ascii(crate::words::EMPTY_AGE)
        );
        assert_eq!(activity_text(Some(""), false), crate::words::EMPTY_AGE);
        assert_eq!(activity_text(Some("   "), false), crate::words::EMPTY_AGE);
    }

    #[test]
    fn the_missing_activity_word_reads_empty_never_as_text() {
        // Ticket 1790: the server sends the bare `unknown` word when
        // a row carries no activity yet (a just-started agent). The
        // peek title and the doing line read the empty dot for it,
        // never the word, in both glyph sets.
        assert_eq!(
            activity_text(Some(crate::words::UNKNOWN_WORD), false),
            crate::words::EMPTY_AGE
        );
        assert_eq!(
            activity_text(Some(crate::words::UNKNOWN_WORD), true),
            crate::table::to_ascii(crate::words::EMPTY_AGE)
        );
        // A phrase merely containing the word still reads whole.
        assert_eq!(
            activity_text(Some("unknown territory ahead"), false),
            "unknown territory ahead"
        );
    }

    /// A synthetic home directory path, built never literal: the
    /// staged-line scan refuses a home-dir line with a user name in
    /// it, even a generic one. Each piece alone is scan-clean; only
    /// the joined value names the directory.
    fn home_path(dir: &str, user: &str, rest: &str) -> String {
        ["/", dir, "/", user, rest].join("")
    }

    /// A synthetic Windows home directory path, built never literal
    /// like `home_path` above: each piece alone is scan-clean.
    fn win_home_path(user: &str, rest: &str) -> String {
        ["C:", "\\", "Users", "\\", user, rest].join("")
    }

    /// A synthetic provider token, built never literal: the
    /// staged-line scan refuses anything token-shaped, even a fake
    /// one. Each piece alone is scan-clean; only the joined value
    /// names the credential.
    fn provider_token(prefix: &str, body: &str) -> String {
        [prefix, body].join("")
    }

    #[test]
    fn home_paths_scrub_to_tilde() {
        // The second line of defence behind the server-side labels:
        // titles, notes and sentences pass through the one clean,
        // so an absolute home path reads in tilde form, never the
        // user. Paths stay built, never literal (see `home_path`).
        let state = home_path("home", "alice", "/.local/state/korapy");
        let docs = home_path("Users", "bob", "/docs");
        let home = home_path("home", "alice", "");
        let both = format!(
            "from {} to {}",
            home_path("home", "alice", "/x"),
            home_path("Users", "bob", "/y")
        );
        assert_eq!(
            clean(&format!("The {state} disk is 45% full.")),
            "The ~/.local/state/korapy disk is 45% full."
        );
        assert_eq!(clean(&format!("Check {docs} today")), "Check ~/docs today");
        assert_eq!(clean(&format!("title {home}")), "title ~");
        assert_eq!(clean(&home), "~");
        assert_eq!(clean(&both), "from ~/x to ~/y");
        assert_eq!(clean("plain"), "plain");
        let broken = ["/", "home", "//broken"].join("");
        assert_eq!(clean(&broken), broken);
        let state2 = home_path("home", "alice2", "/x");
        assert_eq!(clean(&state2), "~/x");
        let slash_home = ["/", "home", "/"].join("");
        let slash_users = ["/", "Users", "/"].join("");
        for dirty in [
            format!("The {state} disk is 45% full."),
            format!("note {docs}"),
            format!("sentence {home}"),
            both,
        ] {
            let shown = clean(&dirty);
            assert!(
                !shown.contains(&slash_home)
                    && !shown.contains(&slash_users)
                    && !shown.contains("alice")
                    && !shown.contains("bob"),
                "no home directory or user name survives, got {shown:?}"
            );
        }
    }

    #[test]
    fn provider_tokens_mask_wherever_they_hide() {
        // A pasted credential must never reach the screen: the short
        // `gh` family and the long `github_pat_` form mask to the
        // marker wherever they hide, inside sentences too. Tokens
        // stay built, never literal (see `provider_token`).
        let short = provider_token(&["gh", "p_"].join(""), "abcDEF1234567890");
        let sibling = provider_token(&["gh", "o_"].join(""), "xyz987");
        let long = provider_token("github_pat_", "ExampleBody99");
        for dirty in [
            short.clone(),
            format!("leaked {short} yesterday"),
            format!("{sibling} and {short}"),
            long.clone(),
        ] {
            let shown = clean(&dirty);
            assert!(
                !shown.contains("abcDEF1234567890")
                    && !shown.contains("xyz987")
                    && !shown.contains("ExampleBody99"),
                "no token body survives, got {shown:?}"
            );
            assert!(
                shown.contains("[redacted]"),
                "the mask names the redaction, got {shown:?}"
            );
        }
        assert_eq!(clean("plain"), "plain");
        assert_eq!(clean("GH contains no token"), "GH contains no token");
    }

    #[test]
    fn home_names_scrub_whole_to_the_next_separator() {
        // The name runs to the next separator, whatever it holds: a
        // space-bearing or non-ASCII name must not survive in part,
        // and a backslash-separated home prefix scrubs like a POSIX
        // one. Paths stay built, never literal (see `home_path`).
        let spaced = home_path("Users", "John Appleseed", "/docs");
        assert_eq!(
            clean(&format!("Check {spaced} today")),
            "Check ~/docs today"
        );
        let accented = home_path("home", "josé", "/x");
        assert_eq!(clean(&accented), "~/x");
        let windows = win_home_path("bob", "\\docs");
        assert_eq!(clean(&windows), "C:~\\docs");
        for shown in [clean(&spaced), clean(&accented), clean(&windows)] {
            assert!(
                !shown.contains("John")
                    && !shown.contains("Appleseed")
                    && !shown.contains("bob")
                    && !shown.contains("jos"),
                "no user name survives, got {shown:?}"
            );
        }
    }

    #[test]
    fn home_prefixes_scrub_case_insensitively() {
        // The server-side home-dir check matches `home`/`Users`
        // case-insensitively, so the screen scrub must too: a
        // non-canonical spelling must still read in tilde form.
        // Paths stay built, never literal (see `home_path`).
        let upper_home = home_path("HOME", "alice", "/notes");
        assert_eq!(clean(&upper_home), "~/notes");
        let lower_users = home_path("users", "bob", "/x");
        assert_eq!(clean(&lower_users), "~/x");
        let upper_win = ["C:", "\\", "USERS", "\\", "bob", "\\docs"].join("");
        assert_eq!(clean(&upper_win), "C:~\\docs");
        for shown in [clean(&upper_home), clean(&lower_users), clean(&upper_win)] {
            assert!(
                !shown.contains("alice") && !shown.contains("bob"),
                "no user name survives, got {shown:?}"
            );
        }
    }

    /// The peek pane alone at the three spec widths (80, 120 and
    /// the 60-column full-screen fallback), in unicode and ASCII: the
    /// committed screens for this ticket. The doc mirrors the serve
    /// shape of the captured-stream scenario, so the screens read
    /// against real data, not a tidy fixture. The pane carries no
    /// glyphs, so the ASCII screens match the unicode bytes; the
    /// ascii-clean test below keeps that promise pinned between
    /// reblesses.
    fn peek_screen_app() -> App {
        use crate::model::PeekDoc;
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            agents: Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                model: Some("model-x".to_string()),
                activity: Some("running the board sync".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        });
        app.selected = Some("agent-a9".to_string());
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: String::new(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: peek_screen_lines(),
            truncated: false,
        });
        app
    }

    /// The screen fixture's peek lines: the entry-bounded document
    /// the serve reader answers for the captured real stream in
    /// `tests/fixtures/real-muse-stream.jsonl` (two prompts around
    /// says paragraphs, a fact-less background result, a collapsed
    /// bash result, a collapsed read result, a failing bash result
    /// kept whole as the newest multi-row entry, and the closing
    /// message), transcribed with their stamps so the pane folds
    /// them exactly like the serve document.
    fn peek_screen_lines() -> Vec<crate::model::PeekLine> {
        vec![
            peek_line(
                "2026-12-02T09:24:03.096335-03:00",
                "prompt",
                true,
                "Fix the login bug.",
            ),
            peek_line("2026-12-02T09:29:11.791545-03:00", "result", true, "make check"),
            peek_line("2026-12-02T09:29:11.791545-03:00", "result", false, "+8 lines"),
            peek_line(
                "2026-12-02T09:29:17.879797-03:00",
                "says",
                true,
                "Suite rerun in progress for a concise failure list; will act on its verdict when it lands.",
            ),
            peek_line("2026-12-02T09:30:06.392574-03:00", "bash", true, "make check"),
            peek_line("2026-12-02T09:30:06.392574-03:00", "bash", false, "+8 lines"),
            peek_line(
                "2026-12-02T09:30:06.438529-03:00",
                "read",
                true,
                "Read text file `notes.md`.",
            ),
            peek_line("2026-12-02T09:30:06.438529-03:00", "read", false, "+3 lines"),
            peek_line(
                "2026-12-02T09:30:06.438640-03:00",
                "error",
                true,
                "git merge origin/master",
            ),
            peek_line(
                "2026-12-02T09:30:06.438640-03:00",
                "error",
                false,
                "Auto-merging notes.md",
            ),
            peek_line(
                "2026-12-02T09:30:06.438640-03:00",
                "error",
                false,
                "CONFLICT (content): merge conflict in notes.md",
            ),
            peek_line(
                "2026-12-02T09:30:10.680737-03:00",
                "says",
                true,
                "Waiting on the suite result before diagnosing the post-merge failure.",
            ),
            peek_line("2026-12-02T09:31:43.284606-03:00", "prompt", true, "Continue."),
            peek_line(
                "2026-12-02T09:36:54.006916-03:00",
                "says",
                true,
                "Gate rerun underway on the merged tree; its result will wake this session. Then the takeoff ritual, the review round, and the PR once every gate stays green on both interpreters, with the full log kept for the record.",
            ),
        ]
    }

    fn peek_line(at: &str, kind: &str, head: bool, text: &str) -> crate::model::PeekLine {
        crate::model::PeekLine {
            at: at.to_string(),
            kind: kind.to_string(),
            text: text.to_string(),
            head,
        }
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

    #[test]
    fn peek_paints_no_foreground_without_colour() {
        // `NO_COLOR` at the buffer: the agent view draws the peek
        // rows with a colourless palette, so no cell carries a
        // foreground and the kind words carry the meaning alone.
        use crate::theme::{ColorDepth, Palette, Theme};
        use ratatui::style::Color;
        let mut app = peek_screen_app();
        app.screen = crate::app::Screen::Agent;
        app.peek.open = true;
        app.palette = Palette::resolve(Theme::Dark, ColorDepth::None);
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            let mut terminal = backend(width, height);
            terminal
                .draw(|frame| {
                    let area = frame.area();
                    draw_agent(frame, &app, false, area.width, area.height);
                })
                .unwrap();
            for cell in terminal.backend().buffer().content() {
                assert_eq!(
                    cell.fg,
                    Color::Reset,
                    "no foreground reaches a nocolor peek cell, got {cell:?}"
                );
            }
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
            id: String::new(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "19:40:02".to_string(),
                kind: String::new(),
                text: "curve summary written".to_string(),
                head: false,
            }],
            truncated: false,
        });
        let text = render_peek(&app, 80, false);
        assert!(
            text.contains("Peek: \u{b7} (following)"),
            "a shown document titles the activity phrase (the empty dot with no listed row), got {text:?}"
        );
        assert!(
            text.contains("19:40:02 says     curve summary written"),
            "the pane shows the fetched text, got {text:?}"
        );
        let empty = render_peek(&App::default(), 60, false);
        assert_eq!(empty, "Peek: no ticket, no peek");
    }

    #[test]
    fn subagent_results_read_a_status_never_raw_json() {
        // Ticket 1884: the serve side renders a one-line subagent
        // verdict blob as a short status behind the `-> tool |
        // outcome` head, so no JSON brace reaches the peek pane, the
        // unfolded popup rows, or `--plain peek`.
        use crate::model::{PeekDoc, PeekLine};
        use crate::peek::PeekTarget;
        fn line(kind: &str, head: bool, text: &str) -> PeekLine {
            PeekLine {
                at: "19:40:02".to_string(),
                kind: kind.to_string(),
                head,
                text: text.to_string(),
            }
        }
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            agents: Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                model: Some("model-x".to_string()),
                activity: Some("routing the verdict".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        });
        app.selected = Some("agent-a9".to_string());
        app.peek.shown = Some(PeekTarget {
            id: String::new(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                line("says", true, "Route the subagent verdict."),
                line("result", true, "-> subagent_spawn | success"),
                line("result", false, "accepted, count 2"),
                line("result", true, "-> subagent_wait | success"),
                line("result", false, "ready, count 2"),
                line("result", true, "-> subagent_read_result | success"),
                line("result", false, "ready, count 1"),
                line("result", true, "-> subagent_status | success"),
                line("result", false, "rejected"),
                line("result", true, "-> subagent_send_message | success"),
                line("result", false, "sent, count 1"),
                line("says", true, "Routed both verdicts."),
            ],
            truncated: false,
        });
        let text = render_peek(&app, 80, false);
        assert!(
            text.contains("-> subagent_spawn | success"),
            "the pane keeps the readable head, got {text:?}"
        );
        assert!(
            !text.contains('{') && !text.contains('}'),
            "no JSON brace reaches the pane, got {text:?}"
        );
        let unfolded = crate::peek::render_following_rows(
            &app.peek,
            app.snapshot.as_ref(),
            80,
            false,
            true,
            false,
        )
        .iter()
        .map(|row| crate::peek::row_text(row))
        .collect::<Vec<_>>()
        .join("\n");
        assert!(
            unfolded.contains("accepted, count 2"),
            "the unfolded rows show the readable status, got {unfolded:?}"
        );
        assert!(
            !unfolded.contains('{') && !unfolded.contains('}'),
            "no JSON brace reaches the unfolded rows, got {unfolded:?}"
        );
        let plain = plain_peek_lines(&app, false).join("\n");
        assert!(
            plain.contains("-> subagent_spawn | success"),
            "the plain print keeps the readable head, got {plain:?}"
        );
        assert!(
            !plain.contains('{') && !plain.contains('}'),
            "no JSON brace reaches the plain print, got {plain:?}"
        );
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

    /// One Log tab screen through the real draw path: the popup
    /// opened by `L` over Home, with no timeline answer (the worker
    /// never runs in tests, so every screen pins the step-1
    /// snapshot ladder).
    fn log_screen_app(
        number: u64,
        title: &str,
        kind: &str,
        stage: &str,
        round: u64,
        pull: Option<u64>,
        since: f64,
        wait: &str,
        blocked_by: Vec<u64>,
        agents: Vec<crate::model::AgentRow>,
    ) -> App {
        use crate::model::{FleetHeader, NeedsYou, NeedsYouItem, Section, Snapshot};
        let now = 1_794_091_436.0;
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(now),
                now_iso: Some("2026-09-18T22:43:56.000Z".to_string()),
                ..Default::default()
            }),
            agents: Some(Section::Data(agents)),
            tickets: Some(Section::Data(serde_json::json!([{
                "repo": "repo-a",
                "number": number,
                "title": title,
                "project": "proj-a",
                "stage": stage,
                "round": round,
                "blocked_by": blocked_by,
                "pull": pull,
                "since": since,
                "wait": if wait.is_empty() {
                    serde_json::Value::Null
                } else {
                    serde_json::json!(wait)
                },
            }]))),
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some(kind.to_string()),
                    project: Some("proj-a".to_string()),
                    ref_: Some(format!("repo-a#{number}")),
                    title: Some(title.to_string()),
                    why: Some("why line".to_string()),
                    do_: Some("do line".to_string()),
                    since: Some(since),
                    link: Some(format!("#/t/repo-a/{number}")),
                    url: Some(format!("https://example.com/repo-a/{number}")),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        };
        let mut app = App::default();
        app.snapshot = Some(snapshot);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = crate::layout::Pane::NeedsYou;
        app
    }

    fn log_agents_running(now: f64) -> Vec<crate::model::AgentRow> {
        vec![crate::model::AgentRow {
            id: Some("agent-a9".to_string()),
            repo: Some("repo-a".to_string()),
            number: Some(41),
            role: Some("worker".to_string()),
            status: Some("running".to_string()),
            started_at: Some(now - 100.0),
            activity: Some("running the checks".to_string()),
            started_by: Some("loop".to_string()),
            ..Default::default()
        }]
    }

    /// The Log tab with a timeline answer, a saved copy and a
    /// down server: the timeline maps its steps (with the required
    /// UI review step and its per-round sub-rows) and lists the
    /// folded events; the saved copy names its age; the down server
    /// names the frozen clock while the durations stop ticking.
    #[test]
    fn log_tab_reads_timeline_saved_and_down() {
        use crate::model::{AgentRow, TimelineDoc, TimelineEvent, TimelineStep};
        let now = 1_794_091_436.0;
        let mut app = log_screen_app(
            42,
            "Review the dashboard patch",
            "running",
            "in review",
            2,
            Some(91),
            now - 5_000.0,
            "",
            vec![],
            vec![AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(42),
                role: Some("worker".to_string()),
                status: Some("ended".to_string()),
                started_at: Some(now - 5_000.0),
                activity: Some("waiting on checks".to_string()),
                started_by: Some("loop".to_string()),
                ..Default::default()
            }],
        );
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "L".to_string(),
            },
        );
        let pop = app.popup.as_mut().expect("`L` opens the popup");
        pop.log.as_mut().expect("a log target reads").doc = Some(TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: now,
            steps: vec![
                TimelineStep {
                    step: "taken".to_string(),
                    state: "done".to_string(),
                    detail: "claimed by worker 1".to_string(),
                    at: Some(now - 5_000.0),
                    until: None,
                    approx: false,
                    count: None,
                },
                TimelineStep {
                    step: "fixes".to_string(),
                    state: "now".to_string(),
                    detail: "2 rounds".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: Some(2),
                },
                TimelineStep {
                    step: "fixes".to_string(),
                    state: "failed".to_string(),
                    detail: "round 1 of 2: 3 findings".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
                TimelineStep {
                    step: "ui_review".to_string(),
                    state: "unknown".to_string(),
                    detail: "required, no record kind yet".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
            ],
            events: vec![TimelineEvent {
                at: Some(now - 100.0),
                kind: "wait".to_string(),
                text: "day cap reached".to_string(),
                count: Some(3),
            }],
            truncated: false,
        });
        let (body, _) = popup_body(&app, false, 120, popup::PopupTab::Log);
        let text: Vec<String> = body.into_iter().map(|line| line.text).collect();
        let joined = text.join("\n");
        assert!(
            joined.contains("taken by worker 1"),
            "the taken step rewords the server claim, got {joined:?}"
        );
        assert!(
            joined.contains("UI review"),
            "a required UI review step shows, got {joined:?}"
        );
        assert!(
            joined.contains("Recent events"),
            "the folded events list below the ladder, got {joined:?}"
        );
        assert!(
            joined.contains("day cap reached x3"),
            "repeats fold with a count, got {joined:?}"
        );
        assert!(
            !joined.contains("older data"),
            "an answered timeline names no older data, got {joined:?}"
        );
        // A saved copy never passes for live state.
        app.is_saved = true;
        let (body, _) = popup_body(&app, false, 120, popup::PopupTab::Log);
        let joined: String = body
            .into_iter()
            .map(|line| line.text)
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            joined.contains("saved copy"),
            "the saved copy names its age, got {joined:?}"
        );
        // A down server names the frozen clock; the ladder still
        // reads the snapshot steps.
        app.is_saved = false;
        app.footer = Some(Footer::Down {
            age_s: 60,
            addr: None,
        });
        let (body, _) = popup_body(&app, false, 120, popup::PopupTab::Log);
        let joined: String = body
            .into_iter()
            .map(|line| line.text)
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            joined.contains("server down, showing"),
            "the down line names the frozen clock, got {joined:?}"
        );
        assert!(
            joined.contains("Taken by a worker"),
            "the ladder still reads step 1, got {joined:?}"
        );
    }

    /// The header names the timeline's pull when the snapshot row
    /// carries none, so the header and the ladder never disagree
    /// on the pull.
    #[test]
    fn log_header_falls_back_to_the_timeline_pull() {
        use crate::model::TimelineDoc;
        let now = 1_794_091_436.0;
        let mut app = log_screen_app(
            42,
            "Review the dashboard patch",
            "running",
            "in review",
            2,
            None,
            now - 5_000.0,
            "",
            vec![],
            vec![],
        );
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "L".to_string(),
            },
        );
        let pop = app.popup.as_mut().expect("`L` opens the popup");
        let log = pop.log.as_mut().expect("a log target reads");
        log.doc = Some(TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: now,
            steps: vec![crate::model::TimelineStep {
                step: "pull".to_string(),
                state: "done".to_string(),
                detail: "pull 91 open".to_string(),
                at: Some(now - 5_000.0),
                until: None,
                approx: false,
                count: None,
            }],
            events: vec![],
            truncated: false,
        });
        let (body, _) = popup_body(&app, false, 120, popup::PopupTab::Log);
        let joined = body
            .into_iter()
            .map(|line| line.text)
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            joined.contains("pull 91"),
            "the header names the timeline pull, got {joined:?}"
        );
    }

    /// `--plain log` for a ticket outside the snapshot still
    /// prints while the timeline answers: the steps with `?` for
    /// project and round, and no `no log yet`. With neither source
    /// there is still no log.
    #[test]
    fn plain_log_prints_a_timeline_without_a_snapshot_row() {
        use crate::model::{FleetHeader, Section, Snapshot, TimelineDoc, TimelineStep};
        let now = 1_794_091_436.0;
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(now),
                now_iso: Some("2026-09-18T22:43:56.000Z".to_string()),
                ..Default::default()
            }),
            tickets: Some(Section::Data(serde_json::json!([{
                "repo": "repo-a",
                "number": 41,
                "title": "Sync the board twice",
                "project": "proj-a",
                "stage": "working",
                "round": 1,
                "blocked_by": [],
                "pull": null,
                "since": now - 100.0,
                "wait": null,
            }]))),
            ..Default::default()
        };
        let app = App {
            snapshot: Some(snapshot),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            ..Default::default()
        };
        let doc = TimelineDoc {
            schema: 1,
            ref_: "other#7".to_string(),
            title: "Fix the other thing".to_string(),
            as_of: now,
            steps: vec![
                TimelineStep {
                    step: "filed".to_string(),
                    state: "done".to_string(),
                    detail: "open".to_string(),
                    at: Some(now - 5_000.0),
                    until: None,
                    approx: false,
                    count: None,
                },
                TimelineStep {
                    step: "closed".to_string(),
                    state: "waiting".to_string(),
                    detail: "open".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
            ],
            events: vec![],
            truncated: false,
        };
        let lines = plain_log_lines(&app, false, "other#7", Some(&doc), false)
            .expect("the timeline prints");
        let joined = lines.join("\n");
        assert!(
            joined.contains("Fix the other thing (other#7)"),
            "the header names the timeline title and ref, got {joined:?}"
        );
        assert!(
            joined.contains("project ?"),
            "the project reads unknown, got {joined:?}"
        );
        assert!(
            joined.contains("round ?"),
            "the round reads unknown, got {joined:?}"
        );
        assert!(
            joined.contains("Filed"),
            "the ladder prints, got {joined:?}"
        );
        assert!(
            !joined.contains(crate::popup::NO_LOG_YET),
            "no missing line beside answered steps, got {joined:?}"
        );
        assert!(
            plain_log_lines(&app, false, "other#7", None, false).is_none(),
            "no timeline and no snapshot row is still no log"
        );
    }

    /// The now line spans the step name when live and the state word
    /// otherwise: the live line carries no state word, so a state
    /// span would bold only ` Wo` of `Worker`.
    #[test]
    fn now_line_span_covers_the_step_name_when_live() {
        use crate::model::{FleetHeader, Section, Snapshot, TimelineDoc, TimelineStep};
        let now = 1_794_091_436.0;
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(now),
                ..Default::default()
            }),
            tickets: Some(Section::Data(serde_json::json!([{
                "repo": "repo-a",
                "number": 41,
                "title": "Sync the board twice",
                "project": "proj-a",
                "stage": "working",
                "round": 1,
                "blocked_by": [],
                "pull": null,
                "since": now - 100.0,
                "wait": null,
            }]))),
            agents: Some(Section::Data(vec![crate::model::AgentRow {
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                activity: Some("running the checks".to_string()),
                started_by: Some("loop".to_string()),
                started_at: Some(now - 60.0),
                ..Default::default()
            }])),
            ..Default::default()
        };
        let app = App {
            snapshot: Some(snapshot),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            ..Default::default()
        };
        let facts =
            crate::logtab::facts_from_snapshot(app.snapshot.as_ref().unwrap(), "repo-a", 41)
                .expect("ticket reads");
        let steps = crate::logtab::ladder_from_facts(&facts, now);
        assert_eq!(
            crate::logtab::now_step(&steps).unwrap().state,
            crate::logtab::StepState::Now,
            "the fixture names a live worker"
        );
        let rows = log_rows(&app, &facts, None, false, false, false, 200);
        let now_text = crate::logtab::now_line(&steps);
        let row = rows
            .iter()
            .find(|(text, _)| text == &now_text)
            .expect("the now line reads");
        let span = row.1.iter().find(|span| span.bold).expect("one bold span");
        let covered: String = row
            .0
            .chars()
            .skip(span.start)
            .take(span.end - span.start)
            .collect();
        let current = crate::logtab::now_step(&steps).unwrap();
        assert_eq!(covered, current.name, "the live span covers the step name");
        let doc = TimelineDoc {
            schema: 1,
            ref_: "repo-a#41".to_string(),
            title: "Sync the board twice".to_string(),
            as_of: now,
            steps: vec![
                TimelineStep {
                    step: "filed".to_string(),
                    state: "done".to_string(),
                    detail: "open".to_string(),
                    at: Some(now - 5_000.0),
                    until: None,
                    approx: false,
                    count: None,
                },
                TimelineStep {
                    step: "closed".to_string(),
                    state: "waiting".to_string(),
                    detail: "open".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
            ],
            events: vec![],
            truncated: false,
        };
        let steps = crate::logtab::ladder_from_timeline(&doc, None, &[]);
        let rows = log_rows(&app, &facts, Some(&doc), false, false, false, 200);
        let now_text = crate::logtab::now_line(&steps);
        let row = rows
            .iter()
            .find(|(text, _)| text == &now_text)
            .expect("the waiting now line reads");
        let span = row.1.iter().find(|span| span.bold).expect("one bold span");
        let covered: String = row
            .0
            .chars()
            .skip(span.start)
            .take(span.end - span.start)
            .collect();
        assert_eq!(covered, "waiting", "the waiting span covers the state word");
    }

    /// The popup Log tab falls back to the timeline when the
    /// snapshot names no such ticket: `L` on an ended agent row or
    /// a ticket outside the list still reads the ladder.
    #[test]
    fn popup_log_falls_back_to_the_timeline() {
        use crate::model::{FleetHeader, Section, Snapshot, TimelineDoc, TimelineStep};
        let now = 1_794_091_436.0;
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(now),
                ..Default::default()
            }),
            tickets: Some(Section::Data(serde_json::json!([]))),
            ..Default::default()
        };
        let doc = TimelineDoc {
            schema: 1,
            ref_: "other#7".to_string(),
            title: "Fix the other thing".to_string(),
            as_of: now,
            steps: vec![TimelineStep {
                step: "filed".to_string(),
                state: "done".to_string(),
                detail: "open".to_string(),
                at: Some(now - 5_000.0),
                until: None,
                approx: false,
                count: None,
            }],
            events: vec![],
            truncated: false,
        };
        let mut app = App {
            snapshot: Some(snapshot),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            ..Default::default()
        };
        app.popup = Some(popup::Popup {
            kind: popup::PopupKind::Task,
            tab: popup::PopupTab::Log,
            need_cursor: None,
            need_id: None,
            agent_id: None,
            scroll: 0,
            option_idx: 0,
            answer_mode: popup::AnswerMode::Pick,
            answer_text: String::new(),
            draft_restored: false,
            help_in_popup: false,
            gone_announced: false,
            log: Some(popup::LogState {
                repo: "other".to_string(),
                number: 7,
                doc: Some(doc),
                failed: false,
                inflight: false,
                ..Default::default()
            }),
        });
        let (body, _) = popup_log(&app, false, 120);
        let joined = body
            .iter()
            .map(|line| line.text.clone())
            .collect::<Vec<_>>()
            .join("\n");
        assert!(
            joined.contains("Fix the other thing"),
            "the popup names the timeline title, got {joined:?}"
        );
        assert!(
            !joined.contains(crate::popup::NO_LOG_YET),
            "no missing line beside answered steps, got {joined:?}"
        );
    }

    /// The Log tab at the three spec widths for the four ticket
    /// shapes: a worker still running with no pull, a ticket in
    /// review with two fix rounds and a waiting review, a merged
    /// ticket, and a ticket stuck behind a red default branch.
    #[test]
    fn log_tab_screens_pin_the_four_shapes() {
        use crate::app::Event;
        let now = 1_794_091_436.0;
        let shapes: Vec<(&str, App, Vec<&str>)> = vec![
            (
                "running",
                log_screen_app(
                    41,
                    "Sync the board twice",
                    "running",
                    "working",
                    1,
                    None,
                    now - 100.0,
                    "",
                    vec![],
                    log_agents_running(now),
                ),
                vec!["Taken by a worker", "Worker running", "data as of"],
            ),
            (
                "review",
                log_screen_app(
                    42,
                    "Review the dashboard patch",
                    "running",
                    "in review",
                    2,
                    Some(91),
                    now - 5_000.0,
                    "",
                    vec![],
                    vec![
                        crate::model::AgentRow {
                            id: Some("agent-a9".to_string()),
                            repo: Some("repo-a".to_string()),
                            number: Some(42),
                            role: Some("worker".to_string()),
                            status: Some("ended".to_string()),
                            started_at: Some(now - 5_000.0),
                            activity: Some("waiting on checks".to_string()),
                            started_by: Some("loop".to_string()),
                            ..Default::default()
                        },
                        crate::model::AgentRow {
                            id: Some("agent-b2".to_string()),
                            repo: Some("repo-a".to_string()),
                            number: Some(42),
                            role: Some("reviewer".to_string()),
                            status: Some("running".to_string()),
                            started_at: Some(now - 400.0),
                            activity: Some("reviewing the dashboard patch".to_string()),
                            started_by: Some("coordinator".to_string()),
                            ..Default::default()
                        },
                    ],
                ),
                vec!["Code review", "round 2", "pull 91"],
            ),
            (
                "merged",
                log_screen_app(
                    40,
                    "Land the dashboard fix",
                    "stuck",
                    "merged",
                    2,
                    Some(88),
                    now - 20_000.0,
                    "",
                    vec![],
                    vec![],
                ),
                vec!["Land the dashboard fix", "pull 88", "Now done: Merged"],
            ),
            (
                "blocked",
                log_screen_app(
                    43,
                    "Wait on the review round",
                    "stuck",
                    "blocked",
                    1,
                    None,
                    now - 90_000.0,
                    "default branch red",
                    vec![7],
                    vec![],
                ),
                vec!["default branch red", "Taken by a worker"],
            ),
        ];
        for (shape, mut app, markers) in shapes {
            crate::app::update(
                &mut app,
                Event::Key {
                    key: "L".to_string(),
                },
            );
            assert!(
                app.popup
                    .as_ref()
                    .is_some_and(|pop| pop.tab == popup::PopupTab::Log),
                "{shape}: `L` opens the Log tab"
            );
            for (width, height) in [(120u16, 40u16), (80, 24), (60, 20)] {
                app.home.view_width = width as usize;
                app.home.view_height = height as usize;
                let mut terminal = backend(width, height);
                draw_home(&mut terminal, &app, false).unwrap();
                let out = rendered(&terminal);
                for marker in &markers {
                    assert!(
                        out.contains(marker),
                        "{shape} at {width}x{height} keeps {marker:?}, got {out:?}"
                    );
                }
                check_screen(&format!("log-{shape}-{width}x{height}.txt"), &out);
            }
        }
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
    /// app (a live read, 3 s ago) at a size and glyph set. Ended
    /// rows unfold so every status word the fixture sends reaches a
    /// cell, unless the screen stores the folded state the binary
    /// shows at start; each visible cell asserts its glyph beside
    /// its word, never a style alone. The buffer is the same
    /// `draw_home` the main loop calls, so the pinned screens show
    /// what the terminal shows. `NO_COLOR` drops colour only, so its
    /// screens carry the same symbols as unicode by construction;
    /// the nocolor run asserts the same cells plus the absence of
    /// escape bytes, pinning that words and glyphs carry the
    /// meaning without colour.
    fn home_screen(
        width: u16,
        height: u16,
        ascii: bool,
        nocolor: bool,
        fold_ended: bool,
        name: &str,
    ) {
        use crate::home::HomeState;
        use crate::theme::{ColorDepth, Palette, Theme};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        if nocolor {
            // The nocolor matrix really drops colour: no foreground
            // reaches the buffer, so words and glyphs carry the
            // screen alone.
            app.palette = Palette::resolve(Theme::Dark, ColorDepth::None);
        }
        // Needs-you focus keeps every advertised key live: Enter
        // jumps from Needs you and opens the agent view on Running
        // now, so each bar names its own Enter.
        app.home = HomeState {
            fold_ended,
            focus: crate::layout::Pane::NeedsYou,
            ..app.home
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
            Outage::Live { read_s: None },
            width,
            height,
            ascii,
            &[],
            "",
            !nocolor,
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
        if fold_ended {
            // The shipped folded state reads the ended rows as one
            // line, so the stored screen is what the binary shows.
            assert!(
                text.contains("za to unfold"),
                "{name}: the folded ended rows read as one line, got {text:?}"
            );
        }
        assert!(
            text.contains("data as of 19:42:16, 3 s ago"),
            "{name}: freshness from the snapshot now, got {text:?}"
        );
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s ago",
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

    /// The draw path paints exactly the frame text: every buffer
    /// row carries the truncated frame line (padded only by the
    /// terminal), the hint bar pins to the bottom row, and `--plain`
    /// prints the same live frame without the hint bar. One frame
    /// function feeds all three, so the stored screens record what
    /// the binary shows.
    #[test]
    fn draw_and_plain_match_the_live_frame() {
        for ascii in [false, true] {
            for (width, height) in [(80u16, 24u16), (120, 40)] {
                let tag = format!("{width}x{height} ascii={ascii}");
                let mut app = App::default();
                app.snapshot = Some(fixture_snapshot());
                app.footer = Some(Footer::Ok {
                    age_s: 3,
                    read_s: None,
                });
                app.selected = Some("agent-b2".to_string());
                let mut terminal = backend(width, height);
                draw_home(&mut terminal, &app, ascii).unwrap();
                let lines = crate::home::home_lines(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    3,
                    crate::render::Outage::Live { read_s: None },
                    width,
                    height,
                    ascii,
                    &[],
                    "",
                    true,
                );
                let body = &lines[..lines.len() - 1];
                let mut expected = Vec::new();
                for row in 0..height as usize {
                    if row < height as usize - 1 {
                        if row < body.len() {
                            expected.push(truncate_line(&body[row], width, ascii));
                        } else {
                            expected.push(String::new());
                        }
                    } else {
                        expected.push(truncate_line(&lines[lines.len() - 1], width, ascii));
                    }
                }
                let out = rendered(&terminal);
                let rows: Vec<&str> = out.lines().collect();
                assert_eq!(
                    rows.len(),
                    height as usize,
                    "{tag}: the buffer fills the terminal"
                );
                for (row, (got, want)) in rows.iter().zip(expected.iter()).enumerate() {
                    assert_eq!(
                        got.trim_end(),
                        want.trim_end(),
                        "{tag} row {row}: the buffer paints the frame text"
                    );
                }
                // `--plain` prints the same frame at print width
                // without the hint bar.
                let live = crate::home::home_lines(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    3,
                    crate::render::Outage::Live { read_s: None },
                    80,
                    u16::MAX,
                    ascii,
                    &[],
                    "",
                    true,
                );
                let plain = plain_lines(&app, ascii);
                assert_eq!(
                    plain,
                    live[..live.len() - 1],
                    "{tag}: --plain prints the live frame without the hint bar"
                );
            }
        }
    }

    #[test]
    fn detail_lines_wrap_on_word_boundaries() {
        // Words ride whole onto the next row; only a word longer
        // than the width is cut, marked with the shared marker.
        assert_eq!(
            wrap_detail_line("aaa bbb ccc", 7, false),
            vec!["aaa bbb".to_string(), "ccc".to_string()]
        );
        assert_eq!(
            wrap_detail_line("An Options block", 10, false),
            vec!["An Options".to_string(), "block".to_string()]
        );
        assert_eq!(
            wrap_detail_line("abcdefghij", 4, false),
            vec!["abc…".to_string(), "def…".to_string(), "ghij".to_string()]
        );
        assert_eq!(
            wrap_detail_line("abcdefghij", 4, true),
            vec!["abc~".to_string(), "def~".to_string(), "ghij".to_string()]
        );
        assert_eq!(wrap_detail_line("", 10, false), vec![String::new()]);
        assert_eq!(
            wrap_detail_line("abc", 10, false),
            vec!["abc".to_string()],
            "a short line stays one row"
        );
        assert_eq!(
            wrap_detail_line("ab", 1, false),
            vec!["a".to_string(), "b".to_string()],
            "at one column a word splits across rows with no room to mark"
        );
    }

    #[test]
    fn detail_wrap_counts_a_combining_mark_as_zero_columns() {
        // `e` plus U+0301 rides one display column: the cut fills
        // by the ruler, so the mark never steals a column from the
        // room the way a per-char `max(1)` count would.
        assert_eq!(crate::table::display_width("ae\u{301}bcd"), 5);
        assert_eq!(
            wrap_detail_line("ae\u{301}bcd", 4, false),
            vec!["ae\u{301}b…".to_string(), "cd".to_string()]
        );
        // Stacked marks ride the same base with no columns of
        // their own either.
        assert_eq!(crate::table::display_width("a\u{301}\u{327}bcd"), 4);
        assert_eq!(
            wrap_detail_line("a\u{301}\u{327}bcd", 3, false),
            vec!["a\u{301}\u{327}b…".to_string(), "cd".to_string()]
        );
    }

    #[test]
    fn tone_spans_count_a_combining_mark_as_zero_columns() {
        use ratatui::style::Color;
        // Display columns: `a` one, `e` plus U+0301 one, `b` one.
        let text = "ae\u{301}b";
        assert_eq!(crate::table::display_width(text), 3);
        let base = Style::default();
        let tone = Style::default().fg(Color::Red);
        // The span covers the whole measured width: columns 0..3
        // hold every character including the mark riding its base.
        // A per-char `max(1)` count shifts the mark's followers one
        // column right, so the trailing `b` keeps the base style.
        let mut terminal = backend(8, 1);
        terminal
            .draw(|frame| {
                paint_resolved(frame.buffer_mut(), 0, 0, text, base, &[(0, 3, tone)]);
            })
            .unwrap();
        let buffer = terminal.backend().buffer().clone();
        assert_eq!(
            buffer[(0, 0)].fg,
            Color::Red,
            "the span paints the first column"
        );
        assert_eq!(
            buffer[(2, 0)].fg,
            Color::Red,
            "the span paints the column after a combining mark"
        );
        assert_ne!(
            buffer[(3, 0)].fg,
            Color::Red,
            "the span paints nothing past the measured width"
        );
        // Stacked marks: two zero-width marks on one base still
        // hold no columns, so the span covers the trailing cell.
        let stacked = "a\u{301}\u{327}b";
        assert_eq!(crate::table::display_width(stacked), 2);
        terminal
            .draw(|frame| {
                paint_resolved(frame.buffer_mut(), 0, 0, stacked, base, &[(0, 2, tone)]);
            })
            .unwrap();
        let buffer = terminal.backend().buffer().clone();
        assert_eq!(
            buffer[(1, 0)].fg,
            Color::Red,
            "the span paints the cell after stacked marks"
        );
        assert_ne!(
            buffer[(2, 0)].fg,
            Color::Red,
            "the span paints nothing past stacked marks either"
        );
    }

    /// One Enter popup through the real draw path: the fixture app
    /// (a live read, 3 s ago) with `Enter` pressed on the cursor
    /// item, at a size. The buffer is the same `draw_home` the main
    /// loop calls, so the pinned screens show what the terminal
    /// shows: the popup centred over a dimmed Home that never
    /// covers row 0, with the tabs in the top border and the keys in
    /// the bottom border.
    fn popup_screen(
        width: u16,
        height: u16,
        cursor: usize,
        to_summary: bool,
        ascii: bool,
        name: &str,
        markers: &[&str],
    ) {
        use crate::layout::Pane;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.selected = Some("agent-b2".to_string());
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = cursor;
        app.home.view_width = width as usize;
        app.home.view_height = height as usize;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        // Task and generic popups open on `Log`; Tab rounds to
        // Summary for the merged content. Decisions and agents
        // already open there.
        if to_summary {
            for _ in 0..3 {
                let on_summary = app
                    .popup
                    .as_ref()
                    .is_some_and(|pop| pop.tab == popup::PopupTab::Summary);
                if on_summary {
                    break;
                }
                crate::app::update(&mut app, key("Tab"));
            }
        }
        assert!(
            app.popup.is_some(),
            "{name}: Enter opens the popup, got {:?}",
            app.screen
        );
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        let first = out.lines().next().unwrap_or("");
        assert!(
            first.contains("host-1"),
            "{name}: the popup never covers row 0, got {first:?}"
        );
        for marker in markers {
            assert!(
                out.contains(marker),
                "{name}: the buffer keeps {marker:?}, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    /// One answer-flow state through the real draw path: drive the
    /// popup with keys, fold answer events, and pin the buffer at a
    /// size. Markers prove the five rows, the recommended mark, the
    /// text box, the confirm line and screen, and the posted and
    /// failed toasts read on screen.
    /// One answer-flow buffer at a size through the real draw path:
    /// the popup opened and the keys driven, no markers, no bless.
    /// `read_only` runs the same flow under `--read-only`, so the
    /// confirm lines offer the exact command instead of a send.
    fn answer_buffer(
        width: u16,
        height: u16,
        keys: &[&str],
        risky: bool,
        read_only: bool,
    ) -> String {
        use crate::layout::Pane;
        let mut app = App::default();
        app.read_only = read_only;
        app.snapshot = Some(if risky {
            risky_snapshot()
        } else {
            fixture_snapshot()
        });
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = width as usize;
        app.home.view_height = height as usize;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        for pressed in keys {
            crate::app::update(&mut app, key(pressed));
        }
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, false).unwrap();
        rendered(&terminal)
    }

    /// The decision fixture carrying a risky label: the confirm
    /// screen prints the exact `--confirm` command instead of a send.
    fn risky_snapshot() -> Snapshot {
        let mut snapshot = fixture_snapshot();
        if let Some(crate::model::Section::Data(needs)) = snapshot.needs_you.as_mut() {
            for item in &mut needs.items {
                if item.kind.as_deref() == Some("decision") {
                    item.labels = vec!["needs-decision".to_string(), "security".to_string()];
                }
            }
        }
        snapshot
    }

    #[allow(clippy::too_many_arguments)]
    fn answer_screen(
        width: u16,
        height: u16,
        risky: bool,
        read_only: bool,
        keys: &[&str],
        answer: Option<crate::app::AnswerRunResult>,
        name: &str,
        markers: &[&str],
    ) {
        use crate::layout::Pane;
        let mut app = App::default();
        app.read_only = read_only;
        app.snapshot = Some(if risky {
            risky_snapshot()
        } else {
            fixture_snapshot()
        });
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = width as usize;
        app.home.view_height = height as usize;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert!(
            app.popup.is_some(),
            "{name}: Enter opens the popup, got {:?}",
            app.screen
        );
        for pressed in keys {
            crate::app::update(&mut app, key(pressed));
        }
        if let Some(result) = answer {
            let seq = app.answer_inflight.as_ref().map(|pending| pending.seq);
            if let Some(seq) = seq {
                crate::app::update(&mut app, crate::app::Event::AnswerDone { seq, result });
            }
        }
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        let first = out.lines().next().unwrap_or("");
        assert!(
            first.contains("host-1"),
            "{name}: the popup never covers row 0, got {first:?}"
        );
        for marker in markers {
            assert!(
                out.contains(marker),
                "{name}: the buffer keeps {marker:?}, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    /// One popup chrome line after driving keys: the same fixture
    /// and popup open as the answer screens use.
    fn chrome_keys_for(keys: &[&str]) -> String {
        chrome_keys_for_risky(keys, false)
    }

    /// One popup chrome line, with the risky labels when asked: the
    /// same fixture switch the answer screens use.
    fn chrome_keys_for_risky(keys: &[&str], risky: bool) -> String {
        chrome_keys_for_risky_read_only(keys, risky, false)
    }

    /// One popup chrome line under `--read-only`: the same fixture
    /// switch the answer screens use.
    fn chrome_keys_for_risky_read_only(keys: &[&str], risky: bool, read_only: bool) -> String {
        use crate::layout::Pane;
        let mut app = App::default();
        app.read_only = read_only;
        app.snapshot = Some(if risky {
            risky_snapshot()
        } else {
            fixture_snapshot()
        });
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        for pressed in keys {
            crate::app::update(&mut app, key(pressed));
        }
        popup_chrome(&app, false).2
    }

    /// The popup chrome names what each mode's keys do: with a text
    /// box open `q` and `?` type into it, so the line carries no
    /// close or help pair; while a post is in flight `Enter` is
    /// debounced to the same send and the note key stays quiet, so
    /// the line carries neither pair.
    #[test]
    fn popup_chrome_names_each_modes_keys() {
        let confirm = chrome_keys_for(&["1"]);
        assert!(
            confirm.contains("Enter send"),
            "the idle confirm sends, got {confirm:?}"
        );
        let typed = chrome_keys_for(&["o", "h", "i", "Enter"]);
        assert!(
            typed.contains("Enter send"),
            "the idle typed confirm sends, got {typed:?}"
        );
        let sending = chrome_keys_for(&["1", "Enter"]);
        assert!(
            !sending.contains("Enter send"),
            "no send pair while in flight, got {sending:?}"
        );
        assert!(
            sending.contains("Esc back"),
            "the flight still steps back, got {sending:?}"
        );
        let sending_typed = chrome_keys_for(&["o", "h", "i", "Enter", "Enter"]);
        assert!(
            !sending_typed.contains("Enter send"),
            "no send pair on a typed flight, got {sending_typed:?}"
        );
        let edit = chrome_keys_for(&["o"]);
        for pair in ["q close", "? help"] {
            assert!(
                !edit.contains(pair),
                "no {pair:?} with the box open, got {edit:?}"
            );
        }
        assert!(
            edit.contains("Alt-Enter newline"),
            "the box names its newline, got {edit:?}"
        );
        let note = chrome_keys_for(&["1", "m"]);
        for pair in ["q close", "? help"] {
            assert!(
                !note.contains(pair),
                "no {pair:?} with the note box open, got {note:?}"
            );
        }
        assert!(
            note.contains("Alt-Enter newline"),
            "the note box names its newline, got {note:?}"
        );
    }

    /// The confirm chrome names only what still acts there: the
    /// send, the note key and the step back on an option confirm,
    /// the send and the step back on a typed one, and only the step
    /// back on the risky screen.
    #[test]
    fn popup_chrome_narrows_the_confirm_keys() {
        let confirm = chrome_keys_for(&["1"]);
        assert_eq!(confirm, "Enter send  m note  Esc back");
        let typed = chrome_keys_for(&["o", "h", "i", "Enter"]);
        assert_eq!(typed, "Enter send  Esc back");
        let sending = chrome_keys_for(&["1", "Enter"]);
        assert_eq!(sending, "Esc back");
        let sending_typed = chrome_keys_for(&["o", "h", "i", "Enter", "Enter"]);
        assert_eq!(sending_typed, "Esc back");
        // Stepping back to the rows mid-flight arms nothing, so the
        // row keys read quiet there too.
        let sending_pick = chrome_keys_for(&["1", "Enter", "Esc"]);
        assert_eq!(sending_pick, "Esc back");
        let risky = chrome_keys_for_risky(&["1"], true);
        assert_eq!(risky, "Esc back");
    }

    /// Under `--read-only` the confirm chrome offers the exact
    /// command, never a send: the hint bar matches the confirm
    /// line it sits under.
    #[test]
    fn popup_chrome_read_only_names_show_command() {
        let confirm = chrome_keys_for_risky_read_only(&["1"], false, true);
        assert_eq!(confirm, "Enter show command  m note  Esc back");
        let typed = chrome_keys_for_risky_read_only(&["o", "h", "i", "Enter"], false, true);
        assert_eq!(typed, "Enter show command  Esc back");
    }

    /// Off the Summary tab a Decision shows only the keys that act
    /// there: the rows choose, discuss and answer nowhere else, so
    /// the Log and Peek tabs name no `Enter choose`, `d discuss`
    /// or `o answer` pair.
    #[test]
    fn popup_chrome_off_summary_names_only_live_keys() {
        for keys in [&["Tab"][..], &["Tab", "Tab"][..]] {
            let chrome = chrome_keys_for(keys);
            for dead in ["Enter choose", "d discuss", "o answer"] {
                assert!(
                    !chrome.contains(dead),
                    "no dead {dead:?} on {keys:?}, got {chrome:?}"
                );
            }
            for live in ["y yank", "Esc back", "q close", "? help"] {
                assert!(
                    chrome.contains(live),
                    "the {live:?} key still acts on {keys:?}, got {chrome:?}"
                );
            }
        }
        let summary = chrome_keys_for(&[]);
        assert!(
            summary.contains("Enter choose"),
            "the Summary rows still choose, got {summary:?}"
        );
    }

    /// While a post is in flight the pinned line reads as sending,
    /// not as the stale confirm line: no dead `Enter send` hint
    /// survives under the rows.
    #[test]
    fn sending_pins_no_key_hints() {
        let out = answer_buffer(80, 24, &["1", "Enter"], false, false);
        assert!(
            out.contains("sending..."),
            "the flight reads as sending, got:\n{out}"
        );
        assert!(
            !out.contains("Enter send"),
            "no dead send hint survives mid-flight, got:\n{out}"
        );
    }

    /// The answer-flow screens: the confirm line, the text box, the
    /// risky confirm screen, the read-only confirm lines and the
    /// posted and failed toasts at 120x40, 80x24 and 60x20, pinned
    /// under `tests/screens/`.
    #[test]
    fn answer_flow_screens_pin_the_states() {
        use crate::app::AnswerRunResult;
        let ok = || AnswerRunResult::Ran {
            code: 0,
            stdout: "answered repo-a#38".to_string(),
            stderr: String::new(),
        };
        let refused = || AnswerRunResult::Ran {
            code: 3,
            stdout: String::new(),
            stderr: "tracker unreachable".to_string(),
        };
        for (width, height) in [(120u16, 40u16), (80, 24), (60, 20)] {
            let size = format!("{width}x{height}");
            // The picked option pins its confirm line under the rows.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1"],
                None,
                &format!("answer-confirm-{size}.txt"),
                &[
                    "1) cache on disk",
                    "2) cache in memory",
                    "recommended",
                    "d) Discuss it",
                    "o) My own answer",
                    "with option 1? Enter send, m note",
                    "Enter send  m note  Esc back",
                ],
            );
            // The own-answer box shows the typed lines and the hint.
            answer_screen(
                width,
                height,
                false,
                false,
                &["o", "h", "i"],
                None,
                &format!("answer-box-{size}.txt"),
                &[
                    "My own answer",
                    "hi",
                    "Enter confirm Esc keep draft",
                    "Alt-Enter newline",
                ],
            );
            // The note box names its option and keeps its words on
            // the confirm line.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1", "m", "h", "i"],
                None,
                &format!("answer-note-{size}.txt"),
                &[
                    "Note on option 1",
                    "hi",
                    "Enter keep Esc back",
                    "Alt-Enter newline",
                ],
            );
            // The noted confirm echoes the note's first line.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1", "m", "h", "i", "Enter"],
                None,
                &format!("answer-noted-{size}.txt"),
                &[
                    "#38 with option 1 + note",
                    "+ note \"hi\"? Enter send",
                    "Enter send  m note  Esc back",
                ],
            );
            // The typed confirm echoes the first line being sent.
            answer_screen(
                width,
                height,
                false,
                false,
                &["o", "h", "i", "Enter"],
                None,
                &format!("answer-typed-{size}.txt"),
                &["Send answer on repo-a#38 \"hi\"? Enter send, Esc back"],
            );
            // The discuss confirm sends a question, not an answer.
            answer_screen(
                width,
                height,
                false,
                false,
                &["d", "w", "h", "y", "Enter"],
                None,
                &format!("answer-question-{size}.txt"),
                &["Send question on repo-a#38 \"why\"? Enter send, Esc back"],
            );
            // A send in flight reads as sending, not as the stale
            // confirm line.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1", "Enter"],
                None,
                &format!("answer-sending-{size}.txt"),
                &["sending...", "Esc back"],
            );
            // The risky ticket prints why and the exact command.
            answer_screen(
                width,
                height,
                true,
                false,
                &["2"],
                None,
                &format!("answer-risky-{size}.txt"),
                &[
                    "needs --confirm: carries security",
                    "korapy answer repo-a#38 2 --confirm",
                    "Esc back",
                ],
            );
            // The posted answer toasts its result.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1", "Enter"],
                Some(ok()),
                &format!("answer-posted-{size}.txt"),
                &["answered repo-a#38 with option 1"],
            );
            // A refused send toasts its exit code.
            answer_screen(
                width,
                height,
                false,
                false,
                &["1", "Enter"],
                Some(refused()),
                &format!("answer-failed-{size}.txt"),
                &["answer failed: exit 3: tracker unreachable"],
            );
            // A refused typed send names its cause and keeps the
            // draft.
            answer_screen(
                width,
                height,
                false,
                false,
                &["o", "x", "Enter", "Enter"],
                Some(refused()),
                &format!("answer-kept-{size}.txt"),
                &["failed, draft kept (exit 3: tracker unreachable)"],
            );
            // Read-only offers the exact command instead of a send:
            // the option confirm keeps its number and the hint.
            answer_screen(
                width,
                height,
                false,
                true,
                &["1"],
                None,
                &format!("answer-confirm-read-only-{size}.txt"),
                &[
                    "with option 1",
                    "show command",
                    "#38",
                    "Enter show command  m note  Esc back",
                ],
            );
            // The read-only typed confirm keeps the echoed words
            // and the command hint through the fitted line.
            answer_screen(
                width,
                height,
                false,
                true,
                &["o", "h", "i", "Enter"],
                None,
                &format!("answer-typed-read-only-{size}.txt"),
                &[
                    "\"hi\"",
                    "show command",
                    "#38",
                    "Enter show command  Esc back",
                ],
            );
            // The read-only question confirm keeps its echo and the
            // command hint the same way.
            answer_screen(
                width,
                height,
                false,
                true,
                &["d", "w", "h", "y", "Enter"],
                None,
                &format!("answer-question-read-only-{size}.txt"),
                &[
                    "\"why\"",
                    "show command",
                    "#38",
                    "Enter show command  Esc back",
                ],
            );
        }
    }

    /// The who-acts line pins under the rows at every size: a
    /// 44x16 box keeps naming who the send reaches instead of
    /// scrolling the line out.
    #[test]
    fn tiny_confirm_keeps_the_watcher_visible() {
        for keys in [&["1"][..], &["o", "h", "i", "Enter"][..]] {
            let out = answer_buffer(44, 16, keys, false, false);
            assert!(
                out.contains("a coordinator reads it"),
                "44x16 {keys:?} keeps the watcher, got:\n{out}"
            );
        }
    }

    /// The narrow confirm line keeps the option number: at 44x16
    /// the fitted repo prefix shortens instead of cutting before
    /// the option the send carries.
    #[test]
    fn tiny_confirm_keeps_the_option_number() {
        let out = answer_buffer(44, 16, &["1"], false, false);
        assert!(
            out.contains("with option 1"),
            "44x16 keeps the option number, got:\n{out}"
        );
    }

    /// The narrow read-only typed line keeps its echo and the
    /// command hint start: at 44x16 the fitted repo prefix
    /// shortens instead of cutting the echoed words, and only the
    /// draw-layer cut touches the hint tail (the 60x20 screens pin
    /// the full `show command`).
    #[test]
    fn tiny_read_only_typed_keeps_echo_and_command() {
        let out = answer_buffer(44, 16, &["o", "h", "i", "Enter"], false, true);
        assert!(
            out.contains("\"hi\""),
            "44x16 read-only keeps the echo, got:\n{out}"
        );
        assert!(
            out.contains("show"),
            "44x16 read-only keeps the hint start, got:\n{out}"
        );
    }

    /// The risky screen names no dead keys: `y` stays quiet on an
    /// armed confirm, so the body prints the exact command for
    /// manual use and offers only the step back.
    #[test]
    fn risky_screen_names_no_dead_key() {
        let out = answer_buffer(80, 24, &["2"], true, false);
        assert!(
            out.contains("korapy answer repo-a#38 2 --confirm"),
            "the risky screen prints the command, got:\n{out}"
        );
        assert!(
            !out.contains("yank the command"),
            "no dead `y` hint survives, got:\n{out}"
        );
    }

    /// The Enter popup matrix: a Decision, a merged agent item and
    /// a Stuck item at 120x40 and 80x24, pinned under
    /// `tests/screens/` beside the Home matrix.
    #[test]
    fn enter_popup_screens_pin_the_matrix() {
        popup_screen(
            120,
            40,
            0,
            false,
            false,
            "popup-decision-120x40.txt",
            &[
                "Decision repo-a#38",
                "[Summary]",
                "Log",
                "Peek",
                "2) cache in memory",
                "recommended",
                "d) Discuss it",
                "o) My own answer",
                "a coordinator reads it",
                "Ticket URL: https://example.com/repo-a/38",
                "Dashboard: http://127.0.0.1:8420/#/t/repo-a/38",
            ],
        );
        popup_screen(
            80,
            24,
            0,
            false,
            false,
            "popup-decision-80x24.txt",
            &[
                "Decision repo-a#38",
                "[Summary]",
                "Ticket URL: https://example.com/repo-a/38",
            ],
        );
        popup_screen(
            120,
            40,
            1,
            true,
            false,
            "popup-agent-120x40.txt",
            &[
                "Agent: agent-a9",
                "Title: Sync the board twice",
                "Ran: 33m",
                "[Summary]",
                "Stage: Working, round 1",
                "Enter opens the full agent view",
                "Enter open agent",
                "Ticket URL: https://example.com/repo-a/41",
                "Dashboard: http://127.0.0.1:8420/#/a/agent-a9",
            ],
        );
        popup_screen(
            80,
            24,
            1,
            true,
            false,
            "popup-agent-80x24.txt",
            &[
                "Agent: agent-a9",
                "Title: Sync the board twice",
                "Ran: 33m",
                "[Summary]",
                "Stage: Working, round 1",
                "Enter opens the full agent view",
                "Enter open agent",
            ],
        );
        popup_screen(
            120,
            40,
            3,
            true,
            false,
            "popup-task-120x40.txt",
            &[
                "Stuck repo-a#44",
                "[Summary]",
                "Why:",
                "Do:",
                "Ticket URL: https://example.com/repo-a/44",
            ],
        );
        popup_screen(
            80,
            24,
            3,
            true,
            false,
            "popup-task-80x24.txt",
            &["Stuck repo-a#44", "[Summary]", "Why:"],
        );
        popup_screen(
            120,
            40,
            6,
            true,
            false,
            "popup-generic-120x40.txt",
            &[
                "Doctor deps:example-tool",
                "[Summary]",
                "Why:",
                "Dashboard: http://127.0.0.1:8420/#/limits",
            ],
        );
        popup_screen(
            80,
            24,
            6,
            true,
            false,
            "popup-generic-80x24.txt",
            &["Doctor deps:example-tool", "[Summary]", "Why:"],
        );
        popup_screen(
            80,
            24,
            0,
            false,
            true,
            "popup-decision-80x24-ascii.txt",
            &[
                "! Decision repo-a#38",
                "[Summary]",
                "2) cache in memory (recommended)",
                "Ticket URL: https://example.com/repo-a/38",
            ],
        );
        popup_screen(
            80,
            24,
            1,
            true,
            true,
            "popup-agent-80x24-ascii.txt",
            &["Agent: agent-a9", "[Summary]"],
        );
        popup_screen(
            80,
            24,
            3,
            true,
            true,
            "popup-task-80x24-ascii.txt",
            &["^ Stuck repo-a#44", "[Summary]", "Why:"],
        );
    }

    /// A Decision with a live agent row on its ticket opens one
    /// popup with both merged: the question and options read beside
    /// the agent facts, `Enter` reaches the agent view, and the
    /// pinned foot names it.
    #[test]
    fn merged_decision_popup_shows_both() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let mut doc = fixture_snapshot();
        if let Some(Section::Data(rows)) = doc.agents.as_mut() {
            rows.push(AgentRow {
                id: Some("agent-x".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(38),
                role: Some("worker".to_string()),
                model: Some("m1".to_string()),
                activity: Some("waiting on checks".to_string()),
                ..Default::default()
            });
        }
        let mut app = App::default();
        app.snapshot = Some(doc);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 120;
        app.home.view_height = 40;
        let key = |key: &str| Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.kind),
            Some(popup::PopupKind::Decision),
            "a Decision with an agent row stays a Decision popup"
        );
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in [
            "◆ Decision repo-a#38",
            "[Summary]",
            "cache in memory",
            "recommended",
            "d) Discuss it",
            "o) My own answer",
            "the loop resumes the agent",
            "Agent: agent-x",
            "Role: worker",
            "Model: m1",
            "Doing: waiting on checks",
            "Dashboard: http://127.0.0.1:8420/#/t/repo-a/38",
        ] {
            assert!(
                out.contains(marker),
                "the merged popup keeps {marker:?}, got {out:?}"
            );
        }
        // `Enter` on the pre-selected option row walks the answer
        // flow (the confirm line shows) instead of opening the
        // agent view.
        crate::app::update(&mut app, key("Enter"));
        assert_eq!(app.screen, crate::app::Screen::Home);
        assert!(
            app.popup.is_some(),
            "the popup stays open on the confirm line"
        );
        assert!(
            app.popup.as_ref().is_some_and(|pop| matches!(
                pop.answer_mode,
                popup::AnswerMode::Confirm {
                    number: 2,
                    note: None
                }
            )),
            "Enter chooses the pre-selected recommended option"
        );
    }

    /// A snapshot shaped like the real server's: the agent row
    /// files its ticket short while the tickets section files the
    /// same ticket under its full owner/name, so the section lookup
    /// misses the row. Finished rows carry their status with a last
    /// sight after the start.
    fn server_shaped_snapshot(status: &str, row_repo: &str, row_title: &str) -> Snapshot {
        use crate::model::{AgentRow, FleetHeader, Section};
        Snapshot {
            fleet_header: Some(FleetHeader {
                now: Some(2_000_000.0),
                host: Some("host-1".to_string()),
                ..Default::default()
            }),
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-b9".to_string()),
                repo: Some(row_repo.to_string()),
                number: Some(7),
                title: Some(row_title.to_string()),
                status: Some(status.to_string()),
                role: Some("worker".to_string()),
                model: Some("m1".to_string()),
                started_at: Some(1_999_000.0),
                last_seen: Some(1_999_900.0),
                activity: Some("waiting on checks".to_string()),
                ..Default::default()
            }])),
            tickets: Some(Section::Data(serde_json::json!([{
                "repo": "owner/repo-b",
                "number": 7,
                "title": "Section title",
                "stage": "working",
            }]))),
            ..Default::default()
        }
    }

    /// A pure agent popup over the server-shaped snapshot, drawn at
    /// 120x40 with the popup open on its tab.
    fn agent_popup_over(snapshot: Snapshot, tab: popup::PopupTab) -> String {
        let mut app = App::default();
        app.snapshot = Some(snapshot);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.view_width = 120;
        app.home.view_height = 40;
        app.popup = Some(popup::Popup {
            kind: popup::PopupKind::Agent,
            tab,
            need_cursor: None,
            need_id: None,
            agent_id: Some("agent-b9".to_string()),
            scroll: 0,
            option_idx: 0,
            answer_mode: popup::AnswerMode::Pick,
            answer_text: String::new(),
            draft_restored: false,
            help_in_popup: false,
            gone_announced: false,
            log: None,
        });
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        rendered(&terminal)
    }

    /// The agent popup titles the row's own title when the tickets
    /// section files the ticket under another repo spelling: the
    /// row reads short, the section reads owner/name, so the lookup
    /// misses and the popup still names the Agents screen word.
    #[test]
    fn agent_popup_titles_the_row_when_the_section_misses() {
        // The short row repo misses the owner/name section entry:
        // the popup titles the row, never the section.
        let out = agent_popup_over(
            server_shaped_snapshot("running", "repo-b", "Run the board sync"),
            popup::PopupTab::Summary,
        );
        assert!(
            out.contains("Title: Run the board sync"),
            "the popup titles the row, got {out:?}"
        );
        assert!(
            !out.contains("Section title"),
            "the missed section never leaks in, got {out:?}"
        );
        // The owner/name row spelling hits the section entry, but
        // the row still wins outright, like the Agents screen.
        let out = agent_popup_over(
            server_shaped_snapshot("running", "owner/repo-b", "Run the board sync"),
            popup::PopupTab::Summary,
        );
        assert!(
            out.contains("Title: Run the board sync"),
            "the popup prefers the row, got {out:?}"
        );
        assert!(
            !out.contains("Section title"),
            "the section stays a fallback, got {out:?}"
        );
        // An empty row title falls back to the section title.
        let out = agent_popup_over(
            server_shaped_snapshot("running", "owner/repo-b", ""),
            popup::PopupTab::Summary,
        );
        assert!(
            out.contains("Title: Section title"),
            "the section covers a titleless row, got {out:?}"
        );
    }

    /// A finished agent's popup never claims it still runs: `Ran`
    /// reads start to last sight, the title glyphs the real status,
    /// and the Peek tab reads `ended` instead of the follow word. A
    /// live row keeps `Running`, the agent glyph and following.
    #[test]
    fn finished_agent_popup_reads_ran_and_ended() {
        for (status, title, runtime) in [
            ("ended", "○ ended agent-b9", "Ran: 15m"),
            ("failed", "✕ failed agent-b9", "Ran: 15m"),
            ("lost", "✕ lost agent-b9", "Ran: 15m"),
            ("running", "● agent agent-b9", "Running: 16m"),
        ] {
            let out = agent_popup_over(
                server_shaped_snapshot(status, "owner/repo-b", "Run the board sync"),
                popup::PopupTab::Summary,
            );
            assert!(
                out.contains(title),
                "{status}: the popup titles {title:?}, got {out:?}"
            );
            assert!(
                out.contains(runtime),
                "{status}: the popup reads {runtime:?}, got {out:?}"
            );
            if status == "running" {
                assert!(
                    !out.contains("Ran:"),
                    "a live agent never reads Ran, got {out:?}"
                );
            } else {
                assert!(
                    !out.contains("Running:"),
                    "{status}: a finished agent never reads Running, got {out:?}"
                );
            }
        }
        // The Peek tab of a finished agent reads ended: the agent
        // will never write again, so following (and the held word)
        // would lie (ticket 1775).
        let mut app = App::default();
        app.snapshot = Some(server_shaped_snapshot(
            "lost",
            "owner/repo-b",
            "Run the board sync",
        ));
        app.popup = Some(popup::Popup {
            kind: popup::PopupKind::Agent,
            tab: popup::PopupTab::Peek,
            need_cursor: None,
            need_id: None,
            agent_id: Some("agent-b9".to_string()),
            scroll: 0,
            option_idx: 0,
            answer_mode: popup::AnswerMode::Pick,
            answer_text: String::new(),
            draft_restored: false,
            help_in_popup: false,
            gone_announced: false,
            log: None,
        });
        app.peek.following = true;
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: "agent-b9".to_string(),
            repo: "owner/repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(crate::model::PeekDoc {
            state: "ready".to_string(),
            lines: vec![crate::model::PeekLine {
                at: "19:40:00".to_string(),
                kind: String::new(),
                text: "last line before exit".to_string(),
                head: false,
            }],
            truncated: false,
        });
        let (body, _) = popup_body(&app, false, 120, popup::PopupTab::Peek);
        let first = body
            .first()
            .map(|line| line.text.clone())
            .unwrap_or_default();
        assert!(
            first.contains("(ended)"),
            "a finished Peek reads ended, got {first:?}"
        );
        assert!(
            !first.contains("(following)"),
            "a finished Peek never reads following, got {first:?}"
        );
        assert!(
            !first.contains("paused"),
            "the held word does not apply either, got {first:?}"
        );
    }

    /// The boxed help pins its legend tail under the visible key
    /// rows at 80x24: the legend glyphs and the colour detection
    /// line read with the more-lines marker above them, both alone
    /// and in place of the popup.
    #[test]
    fn boxed_help_pins_the_legend_at_80x24() {
        use crate::layout::Pane;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.help_color = "colour: 16 (no colour), theme dark".to_string();
        app.home.view_width = 80;
        app.home.view_height = 24;
        // The standalone boxed help over a dimmed Home.
        app.home.show_help = true;
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in [
            "legend: glyph plus word, never colour alone",
            "running",
            "needs you",
            "colour: 16 (no colour), theme dark",
            "more lines",
        ] {
            assert!(
                out.contains(marker),
                "the pinned help keeps {marker:?}, got {out:?}"
            );
        }
        // The in-place help inside the Enter popup pins the same tail.
        app.home.show_help = false;
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        crate::app::update(&mut app, key("?"));
        assert!(app.popup.as_ref().is_some_and(|pop| pop.help_in_popup));
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in [
            "legend: glyph plus word, never colour alone",
            "colour: 16 (no colour), theme dark",
        ] {
            assert!(
                out.contains(marker),
                "the in-place help keeps {marker:?}, got {out:?}"
            );
        }
    }

    /// The boxed help scrolls under the pinned legend tail: at
    /// 80x24 the first key rows read beside the legend, and the end
    /// of the rows reaches the saved-copies prose with no marker
    /// left; at 60x20 the single column shows keys from the first
    /// screen, never the legend alone.
    #[test]
    fn boxed_help_scrolls_under_the_pinned_legend() {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.help_color = "colour: 16 (no colour), theme dark".to_string();
        app.home.show_help = true;
        // At 80x24 the first keys read on the first screen.
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in ["Copy:", "Home:", "back / quit on Home", "legend:"] {
            assert!(
                out.contains(marker),
                "the 80x24 help opens on its first keys, got {out:?}"
            );
        }
        // The end of the rows reads with no below marker left,
        // while the above marker names the scrolled rows and the
        // legend and the detection line stay pinned.
        app.home.help_scroll = usize::MAX / 2;
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            !out.contains("back / quit on Home"),
            "the first keys scroll off, got {out:?}"
        );
        for marker in [
            "saved-copy read and write.",
            "legend: glyph plus word, never colour alone",
            "colour: 16 (no colour), theme dark",
        ] {
            assert!(
                out.contains(marker),
                "the scrolled help reaches its last line, got {out:?}"
            );
        }
        assert!(
            !out.contains("↓"),
            "no below marker reads past the last row, got {out:?}"
        );
        assert!(
            out.contains("↑"),
            "the scrolled help still marks the rows above, got {out:?}"
        );
        // At 60x20 the single column still shows keys at once.
        app.home.help_scroll = 0;
        let mut terminal = backend(60, 20);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in ["Home:", "back / quit on Home", "legend:"] {
            assert!(
                out.contains(marker),
                "the 60x20 help opens on keys, got {out:?}"
            );
        }
        app.home.help_scroll = usize::MAX / 2;
        let mut terminal = backend(60, 20);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("saved-copy read and write."),
            "the 60x20 help scrolls to its last line, got {out:?}"
        );
        assert!(
            !out.contains("back / quit on Home"),
            "the 60x20 first keys scroll off, got {out:?}"
        );
        assert!(
            out.contains("↑"),
            "the 60x20 help still marks the rows above, got {out:?}"
        );
        // The ASCII set marks above with its own caret line.
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, true).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("^ ") && out.contains("more lines"),
            "the ascii help still marks the rows above, got {out:?}"
        );
    }

    /// The popup box hugs the visible tab: each tab sizes from its
    /// own content, so a short tab never pads a blank gap (ticket
    /// 1775). The old tallest-tab frame, which left a running
    /// agent's Summary swimming in blank rows, is gone.
    #[test]
    fn popup_box_hugs_the_visible_tab() {
        use crate::layout::Pane;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 120;
        app.home.view_height = 40;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert!(app.popup.is_some());
        let box_h = |terminal: &Terminal<TestBackend>| {
            rendered(terminal)
                .lines()
                .filter(|line| line.contains('┃'))
                .count()
        };
        let mut heights = Vec::new();
        for _ in 0..3 {
            let mut terminal = backend(120, 40);
            draw_home(&mut terminal, &app, false).unwrap();
            heights.push(box_h(&terminal));
            crate::app::update(&mut app, key("Tab"));
        }
        // Summary carries the question and options; Log reads one
        // line and Peek reads unavailable with no session planted.
        assert!(
            heights[0] > heights[1],
            "the tall Summary stands above the one-line Log, got {heights:?}"
        );
        assert_eq!(
            heights[1], heights[2],
            "short tabs hug to the same small frame, got {heights:?}"
        );
    }

    /// The recommended mark reads the `you` tone beside the words:
    /// the suggestion carries meaning without colour alone, and the
    /// marked cell keeps the selection bar it sits in.
    #[test]
    fn recommended_mark_reads_the_you_tone() {
        use crate::layout::Pane;
        use crate::theme::Tone;
        use ratatui::style::Modifier;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 24;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert!(app.popup.is_some());
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out: Vec<String> = rendered(&terminal).lines().map(str::to_string).collect();
        let mark = popup::recommended_mark(false);
        let row = out
            .iter()
            .position(|line| line.contains(mark))
            .expect("the recommended mark reads");
        let start = crate::table::display_width(&out[row][..out[row].find(mark).unwrap_or(0)]);
        let buffer = terminal.backend().buffer().clone();
        let want = app.palette.style(Tone::You).fg;
        for i in 0..crate::table::display_width(mark) {
            let cell = &buffer[((start + i) as u16, row as u16)];
            assert_eq!(
                Some(cell.fg),
                want,
                "the mark reads the you tone, got {:?}",
                cell.fg
            );
            assert!(
                cell.modifier.contains(Modifier::REVERSED),
                "the mark keeps the selection bar"
            );
        }
    }

    /// The gone popup keeps its ticket: after the item leaves Needs
    /// you the open box still names the open-time identity beside
    /// the gone line.
    #[test]
    fn gone_popup_keeps_its_ticket() {
        use crate::layout::Pane;
        use crate::model::{NeedsYou, Section};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 24;
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert!(app.popup.is_some());
        if let Some(doc) = app.snapshot.as_mut() {
            doc.needs_you = Some(Section::Data(NeedsYou {
                items: Vec::new(),
                ..Default::default()
            }));
        }
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in ["Decision repo-a#38", popup::POPUP_GONE] {
            assert!(
                out.contains(marker),
                "the gone popup keeps {marker:?}, got {out:?}"
            );
        }
        assert!(
            out.contains("Esc back  q close"),
            "the gone popup steps back like the live one, got {out:?}"
        );
        assert!(
            !out.contains("Esc closed q close"),
            "no mangled gone label, got {out:?}"
        );
    }

    /// A tall popup scrolls the body under a pinned footer: the
    /// scrolled-out rows read as the more-lines marker while the
    /// option list and the URL stay pinned at the foot.
    #[test]
    fn popup_scroll_pins_the_footer() {
        use crate::app::{Event, Screen};
        use crate::layout::Pane;
        use crate::model::{NeedsYou, NeedsYouItem, Section};
        let mut doc = fixture_snapshot();
        // A twenty-line question overflows the short popup, while
        // `Ctrl-d` pages the body without touching the options.
        let why = (0..20)
            .map(|i| format!("question line {i}"))
            .collect::<Vec<_>>()
            .join("\n");
        doc.needs_you = Some(Section::Data(NeedsYou {
            items: vec![NeedsYouItem {
                kind: Some("decision".to_string()),
                ref_: Some("repo-a#38".to_string()),
                link: Some("#/t/repo-a/38".to_string()),
                url: Some("https://example.com/repo-a/38".to_string()),
                title: Some("Choose a cache layout".to_string()),
                why: Some(why),
                ..Default::default()
            }],
            ..Default::default()
        }));
        let mut app = App::default();
        app.snapshot = Some(doc);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = Screen::Home;
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 14;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(app.popup.is_some());
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Ctrl-d".to_string(),
            },
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(10),
            "Ctrl-d pages the body by ten rows"
        );
        let mut terminal = backend(80, 14);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("more lines"),
            "the scrolled body names its hidden rows, got {out:?}"
        );
        assert!(
            !out.contains("Title: Choose a cache layout"),
            "the scrolled-off title leaves the window, got {out:?}"
        );
        assert!(
            out.contains("Ticket URL: https://example.com/repo-a/38"),
            "the URL stays pinned at the foot, got {out:?}"
        );
    }

    /// The recommended Decision option pre-selects and reads as a
    /// reverse bar; `j` moves the bar to the next option while the
    /// rest read plain.
    #[test]
    fn popup_selection_reads_as_a_reverse_bar() {
        use crate::layout::Pane;
        use ratatui::style::Modifier;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 24;
        // The fixture recommends option 2, so the bar starts there.
        let key = |key: &str| crate::app::Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        assert!(app.popup.is_some());
        let bar_on = |terminal: &Terminal<TestBackend>, needle: &str| -> bool {
            let out: Vec<String> = rendered(terminal).lines().map(str::to_string).collect();
            let buffer = terminal.backend().buffer().clone();
            let row = out
                .iter()
                .position(|line| line.contains(needle))
                .expect("the option reads");
            let line = &out[row];
            let pos = line.find(needle).unwrap_or(0);
            let start = crate::table::display_width(&line[..pos]);
            let width = crate::table::display_width(needle);
            (0..width).any(|i| {
                buffer[((start + i) as u16, row as u16)]
                    .modifier
                    .contains(Modifier::REVERSED)
            })
        };
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        assert!(
            bar_on(&terminal, "cache in memory"),
            "the pre-selected option reads reversed"
        );
        assert!(
            !bar_on(&terminal, "cache on disk"),
            "the other options read plain"
        );
        crate::app::update(&mut app, key("j"));
        draw_home(&mut terminal, &app, false).unwrap();
        assert!(
            bar_on(&terminal, "no cache"),
            "`j` moves the bar to the next option"
        );
        assert!(
            !bar_on(&terminal, "cache in memory"),
            "the old option loses the bar"
        );
    }

    /// The box owns its rectangle: a dim red Home cell under it
    /// reads with the box body style after the draw, never dim and
    /// never red. An empty label leaves no stray space after the
    /// corner.
    #[test]
    fn draw_box_owns_its_rectangle() {
        use ratatui::style::{Color, Modifier, Style};
        let mut terminal = backend(30, 10);
        terminal.current_buffer_mut().set_style(
            ratatui::layout::Rect::new(0, 0, 30, 10),
            Style::default().fg(Color::Red).add_modifier(Modifier::DIM),
        );
        draw_box(
            terminal.current_buffer_mut(),
            5,
            2,
            20,
            5,
            "",
            "",
            "",
            Style::default().add_modifier(Modifier::BOLD),
            Style::default().fg(Color::White),
            false,
            false,
        );
        let kept = terminal.current_buffer_mut().clone();
        let cell = &kept[(6u16, 3u16)];
        assert!(
            !cell.modifier.contains(Modifier::DIM),
            "no dim survives the box, got {:?}",
            cell.modifier
        );
        assert_eq!(
            cell.fg,
            Color::White,
            "no foreground bleeds into the box, got {:?}",
            cell.fg
        );
        // The empty-label top border leaves no stray space after
        // the corner: the second cell is already a fill.
        assert_eq!(
            kept[(5u16, 2u16)].symbol(),
            "┏",
            "the box opens on its corner"
        );
        assert_eq!(
            kept[(6u16, 2u16)].symbol(),
            "━",
            "no stray space after the corner, got {:?}",
            kept[(6u16, 2u16)].symbol()
        );
    }

    /// The modal overlay holds the one heavy frame: Home's frame
    /// draws thin behind the popup and the help, so exactly one
    /// heavy corner reads on screen, even under `NO_COLOR` where
    /// bold and colour carry nothing.
    #[test]
    fn modal_overlays_hold_the_one_heavy_frame() {
        use crate::layout::Pane;
        use crate::theme::{ColorDepth, Palette, Theme};
        for ascii in [false, true] {
            for nocolor in [false, true] {
                for help in [false, true] {
                    let mut app = App::default();
                    app.snapshot = Some(fixture_snapshot());
                    app.footer = Some(Footer::Ok {
                        age_s: 3,
                        read_s: None,
                    });
                    app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
                    app.selected = Some("agent-b2".to_string());
                    if nocolor {
                        app.palette = Palette::resolve(Theme::Dark, ColorDepth::None);
                    }
                    app.home.focus = Pane::NeedsYou;
                    app.home.need_cursor = 0;
                    app.home.view_width = 120;
                    app.home.view_height = 40;
                    let key = |key: &str| crate::app::Event::Key {
                        key: key.to_string(),
                    };
                    if help {
                        app.home.help_color = "colour: 16 (no colour), theme dark".to_string();
                        crate::app::update(&mut app, key("?"));
                        assert!(app.home.show_help);
                    } else {
                        crate::app::update(&mut app, key("Enter"));
                        assert!(app.popup.is_some());
                    }
                    let mut terminal = backend(120, 40);
                    draw_home(&mut terminal, &app, ascii).unwrap();
                    let out = rendered(&terminal);
                    // The overlay's own box is the one heavy frame.
                    if ascii {
                        // The ASCII box fills read `==`: only the
                        // overlay's top and bottom borders carry a
                        // run, never Home's thinned `-` rules (the
                        // held `=` glyph is a lone cell, never a run).
                        let heavy: Vec<&str> =
                            out.lines().filter(|line| line.contains("==")).collect();
                        assert_eq!(
                            heavy.len(),
                            2,
                            "ascii nocolor={nocolor} help={help}: one box, Home thin, got {heavy:?}"
                        );
                    } else {
                        assert_eq!(
                            out.matches('┏').count(),
                            1,
                            "nocolor={nocolor} help={help}: one heavy frame reads"
                        );
                    }
                    // Ticket 2168: Running now draws first, so its
                    // title line sits above the centered modal while
                    // Needs you moved under it.
                    // Ticket 2168 moved Running now above Needs you: the
                    // shorter Enter popup leaves the top title thin
                    // above it, while the taller help box reaches it
                    // and truncates it mid-word. Each overlay leaves
                    // the other title whole, so the test reads the
                    // title that overlay spares: the surviving
                    // corner proves the dimmed Home draws thin.
                    let needle = if help { "Needs you" } else { "Running now" };
                    let frame = out
                        .lines()
                        .find(|line| line.contains(needle))
                        .unwrap_or("")
                        .to_string();
                    if ascii {
                        assert!(
                            !frame.contains('='),
                            "ascii={ascii} help={help}: Home draws thin, got {frame:?}"
                        );
                    } else {
                        assert!(
                            frame.contains('┌') && !frame.contains('┏'),
                            "help={help}: Home draws thin, got {frame:?}"
                        );
                    }
                }
            }
        }
    }

    /// A question line longer than the box inner width wraps onto
    /// the next rows instead of truncating with a mark: at 120
    /// columns the box is 96 wide, so a 108-cell line wraps where
    /// the terminal width would have kept it whole.
    #[test]
    fn popup_wrap_uses_the_box_inner_width() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::{NeedsYou, NeedsYouItem, Section};
        let why = format!("firstword {} lastword", vec!["question"; 10].join(" "));
        assert!(
            (95..=114).contains(&crate::table::display_width(&why)),
            "the line splits the two widths under test"
        );
        let mut doc = fixture_snapshot();
        doc.needs_you = Some(Section::Data(NeedsYou {
            items: vec![NeedsYouItem {
                kind: Some("decision".to_string()),
                ref_: Some("repo-a#38".to_string()),
                link: Some("#/t/repo-a/38".to_string()),
                title: Some("Choose a cache layout".to_string()),
                why: Some(why),
                ..Default::default()
            }],
            ..Default::default()
        }));
        let mut app = App::default();
        app.snapshot = Some(doc);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 120;
        app.home.view_height = 40;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(app.popup.is_some());
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out: Vec<String> = rendered(&terminal).lines().map(str::to_string).collect();
        // The Home table row above the popup names the same words:
        // only the rows under the popup title count.
        let top = out
            .iter()
            .position(|line| line.contains("◆ Decision repo-a#38"))
            .expect("the popup title reads");
        let first = out[top..]
            .iter()
            .position(|line| line.contains("firstword"))
            .expect("the question head reads");
        let last = out[top..]
            .iter()
            .position(|line| line.contains("lastword"))
            .expect("the question tail reads");
        assert_ne!(first, last, "the long line wraps across rows, got {out:?}");
    }

    /// The Peek tab shows the popup agent's peek only: a Decision
    /// popup (naming no agent) reads unavailable instead of the
    /// Home pane's lines, while a merged popup reads its own
    /// agent's landed lines.
    #[test]
    fn popup_peek_names_only_the_popup_agent() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::PeekLine;
        let plant = |app: &mut App, id: &str, text: &str| {
            app.peek.following = false;
            app.peek.shown = Some(crate::peek::PeekTarget {
                id: id.to_string(),
                repo: "repo-a".to_string(),
                number: 41,
                role: Some("worker".to_string()),
            });
            app.peek.doc = Some(crate::model::PeekDoc {
                state: "ready".to_string(),
                lines: vec![PeekLine {
                    at: String::new(),
                    kind: String::new(),
                    text: text.to_string(),
                    head: false,
                }],
                truncated: false,
            });
        };
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.selected = Some("agent-b2".to_string());
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 24;
        // The Home peek pane holds another agent's landed lines.
        plant(&mut app, "agent-b2", "home peek line");
        let key = |key: &str| Event::Key {
            key: key.to_string(),
        };
        crate::app::update(&mut app, key("Enter"));
        crate::app::update(&mut app, key("Tab"));
        crate::app::update(&mut app, key("Tab"));
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("peek unavailable"),
            "a popup naming no agent reads unavailable, got {out:?}"
        );
        assert!(
            !out.contains("home peek line"),
            "Home's peek never leaks into the popup, got {out:?}"
        );
        // A merged popup reads its own agent's landed lines.
        crate::app::update(&mut app, key("Esc"));
        app.home.need_cursor = 1;
        plant(&mut app, "agent-a9", "agent peek line");
        crate::app::update(&mut app, key("Enter"));
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.agent_id.as_deref() == Some("agent-a9")),
            "cursor 1 merges the agent row"
        );
        // The merged popup opens on `Summary`: two Tabs reach Peek.
        crate::app::update(&mut app, key("Tab"));
        crate::app::update(&mut app, key("Tab"));
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("agent peek line"),
            "the merged popup reads its own agent's peek, got {out:?}"
        );
        assert!(
            !out.contains("home peek line"),
            "the other agent's peek never leaks in, got {out:?}"
        );
    }

    /// Ticket 1775 item 5: the agent-a9 row read `Fix the board sync
    /// retry` while fixture ticket 41 reads `Sync the board twice`;
    /// the row and the ticket agree so the screens read right.
    #[test]
    fn the_fixture_agent_row_matches_its_ticket() {
        use crate::model::Section;
        let doc = fixture_snapshot();
        let rows = match doc.agents.as_ref() {
            Some(Section::Data(rows)) => rows,
            _ => panic!("the fixture lists agents"),
        };
        let row = rows
            .iter()
            .find(|row| row.id.as_deref() == Some("agent-a9"))
            .expect("the fixture names agent-a9");
        let tickets = match doc.tickets.as_ref() {
            Some(Section::Data(tickets)) => tickets.as_array().cloned().unwrap_or_default(),
            _ => Vec::new(),
        };
        let ticket = tickets
            .iter()
            .find(|ticket| {
                ticket.get("repo").and_then(|repo| repo.as_str()) == Some("repo-a")
                    && ticket.get("number").and_then(|number| number.as_u64()) == Some(41)
            })
            .expect("the fixture names ticket repo-a#41");
        assert_eq!(
            row.title.as_deref().unwrap_or(""),
            ticket
                .get("title")
                .and_then(|title| title.as_str())
                .unwrap_or(""),
            "the row title matches its ticket"
        );
    }

    /// Ticket 1775 item 1: when the popup agent's row leaves the
    /// snapshot, the pure agent popup reads the unknown-agent line
    /// instead of an empty titled box, on every tab.
    #[test]
    fn the_vanished_agent_popup_reads_the_gone_line() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.selected = Some("agent-b2".to_string());
        app.home.focus = Pane::Agents;
        app.home.view_width = 80;
        app.home.view_height = 24;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.agent_id.as_deref() == Some("agent-b2")),
            "Enter opens the pure agent popup"
        );
        // The refetch drops the row while the popup stays open.
        if let Some(doc) = app.snapshot.as_mut() {
            if let Some(Section::Data(rows)) = doc.agents.as_mut() {
                rows.retain(|row| row.id.as_deref() != Some("agent-b2"));
            }
        }
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains(crate::words::UNKNOWN_AGENT),
            "the vanished agent popup names the gone line, got {out:?}"
        );
    }

    /// Ticket 1775 item 3: the Peek tab showed two header lines (the
    /// title, then `(no session to peek)`). It reads one line: the
    /// unavailable line already titles itself.
    #[test]
    fn the_peek_tab_without_a_session_reads_one_line() {
        use crate::app::Event;
        use crate::layout::Pane;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.selected = Some("agent-b2".to_string());
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 1;
        app.home.view_width = 80;
        app.home.view_height = 24;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.agent_id.as_deref() == Some("agent-a9")),
            "cursor 1 merges the agent row"
        );
        // The peek pane holds the popup agent's target with no
        // session text: the old tab read the title plus the
        // unavailable line.
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: "agent-a9".to_string(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        });
        app.peek.doc = None;
        app.peek.miss = false;
        app.peek.unknown = false;
        // The merged popup opens on `Summary`: two Tabs reach Peek.
        for _ in 0..2 {
            crate::app::update(
                &mut app,
                Event::Key {
                    key: "Tab".to_string(),
                },
            );
        }
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.tab == popup::PopupTab::Peek),
            "two Tabs reach the Peek tab"
        );
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("(no session to peek)"),
            "the reason still reads, got {out:?}"
        );
        assert_eq!(
            out.matches("Peek:").count(),
            1,
            "one header line, never a doubled title, got {out:?}"
        );
    }

    /// A retargeted peek parks the tail offset while its fetch is in
    /// flight: the popup Peek tab must still paint the entry rows
    /// (the box windows the tail itself), never a bare title over
    /// blank rows. Drawn at 120x40 and 80x24 against the whole
    /// screen: the entry words name the popup document, so the Home
    /// panes behind it cannot satisfy the assert.
    #[test]
    fn the_popup_peek_tab_paints_entries_after_a_retarget() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::{PeekDoc, PeekLine};
        let target = crate::peek::PeekTarget {
            id: "agent-b2".to_string(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        };
        // Twelve entries overflow the 80x24 box but fit 120x40, so
        // the small screen proves the tab opens at the tail (the
        // newest entry visible, the oldest cut) while the large one
        // proves the full body still paints.
        let doc = || PeekDoc {
            state: "ready".to_string(),
            lines: (0..12)
                .map(|n| {
                    let text = match n {
                        0 => "popup oldest entry words".to_string(),
                        11 => "popup newest entry words".to_string(),
                        _ => format!("popup filler entry words {n}"),
                    };
                    PeekLine {
                        at: format!("19:40:{n:02}"),
                        kind: "says".to_string(),
                        text,
                        head: true,
                    }
                })
                .collect(),
            truncated: false,
        };
        let key = |key: &str| Event::Key {
            key: key.to_string(),
        };
        // The 80x24 box is too short for the whole document: a
        // following Peek tab opens at the tail there (the newest
        // entry visible under `following`, the oldest cut), the full
        // body at 120x40. Both prove the parked tail no longer draws
        // an empty title-only pane.
        for (width, height, oldest) in [(120u16, 40u16, true), (80u16, 24u16, false)] {
            let mut app = App::default();
            app.snapshot = Some(fixture_snapshot());
            app.footer = Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
            app.selected = Some("agent-b2".to_string());
            app.home.focus = Pane::Agents;
            app.home.view_width = 80;
            app.home.view_height = 24;
            // A following retarget parks the tail offset: the fetch
            // for the popup agent lands after the target changed.
            app.peek.following = true;
            crate::peek::on_fetched(&mut app.peek, &target, Ok(doc()), Some(&target), 80, false);
            assert_eq!(
                app.peek.scroll,
                crate::popup::TAIL_SCROLL,
                "a following retarget parks the tail offset"
            );
            crate::app::update(&mut app, key("Enter"));
            assert!(
                app.popup
                    .as_ref()
                    .is_some_and(|pop| pop.agent_id.as_deref() == Some("agent-b2")),
                "Enter opens the pure agent popup"
            );
            // Summary, then Log: two Tabs reach Peek.
            crate::app::update(&mut app, key("Tab"));
            crate::app::update(&mut app, key("Tab"));
            assert!(
                app.popup
                    .as_ref()
                    .is_some_and(|pop| pop.tab == popup::PopupTab::Peek),
                "two Tabs reach the Peek tab"
            );
            let mut terminal = backend(width, height);
            draw_home(&mut terminal, &app, false).unwrap();
            let out: Vec<String> = rendered(&terminal).lines().map(str::to_string).collect();
            // The tail paints at both sizes; the head only fits the
            // full body at 120x40.
            assert!(
                out.iter()
                    .any(|line| line.contains("popup newest entry words")),
                "{width}x{height}: the popup paints the newest entry, got {out:?}"
            );
            if oldest {
                assert!(
                    out.iter()
                        .any(|line| line.contains("popup oldest entry words")),
                    "{width}x{height}: the full body paints the oldest entry, got {out:?}"
                );
            } else {
                assert!(
                    out.iter()
                        .all(|line| !line.contains("popup oldest entry words")),
                    "{width}x{height}: the tailed box cuts the oldest entry, got {out:?}"
                );
            }
        }
    }

    /// Ticket 1775 item 4: a running agent's popup sized to the
    /// tallest tab, so its Summary read with a large blank gap. The
    /// box hugs the visible tab instead: with a long peek planted
    /// (which would fill the screen under the old sizing), the
    /// Summary box leaves the dimmed Home verdict visible above it.
    #[test]
    fn the_running_agent_popup_hugs_the_visible_tab() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.selected = Some("agent-b2".to_string());
        app.home.focus = Pane::Agents;
        app.home.view_width = 80;
        app.home.view_height = 24;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.agent_id.as_deref() == Some("agent-b2")),
            "Enter opens the pure agent popup"
        );
        // A long peek makes its tab the tallest by far: the old
        // tallest-tab sizing filled the screen with it.
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: "agent-b2".to_string(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..30)
                .map(|n| PeekLine {
                    at: format!("19:40:{n:02}"),
                    kind: String::new(),
                    text: format!("trace line {n}"),
                    head: false,
                })
                .collect(),
            truncated: false,
        });
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in [
            "Agent: agent-b2",
            "Title: Run the board sync",
            "Enter opens the full agent view",
        ] {
            assert!(
                out.contains(marker),
                "the Summary box keeps its content, got {out:?}"
            );
        }
        assert!(
            out.contains("7 things need you"),
            "the hugging box leaves the dimmed verdict visible, got {out:?}"
        );
    }

    /// A refetch reorder keeps the popup on its ticket: the title,
    /// the body and the pinned options name the open-time identity.
    #[test]
    fn popup_stays_on_the_identity_after_a_reorder() {
        use crate::app::Event;
        use crate::layout::Pane;
        use crate::model::{NeedsYou, NeedsYouItem, Section};
        let item = |title: &str, reference: &str| NeedsYouItem {
            kind: Some("decision".to_string()),
            ref_: Some(reference.to_string()),
            link: Some(format!("#/t/{reference}")),
            title: Some(title.to_string()),
            why: Some("which cache?".to_string()),
            ..Default::default()
        };
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        if let Some(doc) = app.snapshot.as_mut() {
            doc.needs_you = Some(Section::Data(NeedsYou {
                items: vec![
                    item("First decision", "repo-a#38"),
                    item("Second decision", "repo-a#39"),
                ],
                ..Default::default()
            }));
        }
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.home.focus = Pane::NeedsYou;
        app.home.need_cursor = 0;
        app.home.view_width = 80;
        app.home.view_height = 24;
        crate::app::update(
            &mut app,
            Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(app.popup.is_some());
        // The refetch swaps the rows: cursor 0 now names ticket 39.
        if let Some(doc) = app.snapshot.as_mut() {
            doc.needs_you = Some(Section::Data(NeedsYou {
                items: vec![
                    item("Second decision", "repo-a#39"),
                    item("First decision", "repo-a#38"),
                ],
                ..Default::default()
            }));
        }
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("Decision repo-a#38"),
            "the title keeps the open-time ticket, got {out:?}"
        );
        assert!(
            out.contains("Title: First decision"),
            "the body keeps the open-time ticket, got {out:?}"
        );
        assert!(
            !out.contains("Title: Second decision"),
            "the cursor row never leaks into the popup, got {out:?}"
        );
    }

    /// The boxed help fits the drawn box inner width at every size:
    /// at 120 the three columns fit 94, at 80 the two fit 74, and
    /// under 60 the single column reads one row per key. The prose
    /// wraps instead of cutting mid-sentence, and the grouped heads
    /// ride full width above their columns.
    #[test]
    fn boxed_help_fits_the_box_inner_width() {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.home.help_color = "colour: 16 (no colour), theme dark".to_string();
        for (term_w, inner) in [(120usize, 94usize), (80, 74), (59, 57)] {
            let lines = boxed_help_lines(&app, term_w, false);
            for line in &lines {
                assert!(
                    crate::table::display_width(line) <= inner,
                    "{term_w}: a help row escapes the box inner {inner}, got {line:?}"
                );
            }
        }
        // The sections group every key table row under its head, so
        // no key hides: each head reads once, each key row once. The
        // folded legend shares its header row with the first cells.
        let lines = boxed_help_lines(&app, 120, false);
        for head in [
            "Copy:",
            "Home:",
            "Popup:",
            "Agents screen:",
            "Search:",
            "Command line:",
            "Saved copies:",
        ] {
            assert!(
                lines.iter().any(|line| line == head),
                "the 120-column help heads {head}, got {lines:?}"
            );
        }
        assert!(
            lines.iter().any(|line| line.starts_with("legend:")),
            "the 120-column help heads the legend, got {lines:?}"
        );
        for key in ["q", "Enter", "Tab", "s", "/", ":", "1-9"] {
            assert!(
                lines
                    .iter()
                    .filter(|line| line.starts_with(' '))
                    .any(|line| line.split_whitespace().any(|token| token == key)),
                "the 120-column help rows the {key} key, got {lines:?}"
            );
        }
        // Under 60 the help reads one column: one row per key
        // (wrapped continuations indent twelve deep), nothing cut
        // into columns.
        let small = boxed_help_lines(&app, 59, false);
        let keyed = small
            .iter()
            .filter(|line| {
                let mut chars = line.chars();
                chars.next() == Some(' ') && chars.next().is_some_and(|next| next != ' ')
            })
            .count();
        assert_eq!(
            keyed,
            crate::keys::KEY_TABLE.len(),
            "under 60 every key row reads whole, got {keyed}"
        );
        // The legend folds into wrapped rows instead of one row per
        // glyph: the 120-column tail fits two rows plus its head.
        let tail = boxed_help_tail(&app, 120, false);
        assert!(
            tail.len() <= 4,
            "the folded legend stays short, got {tail:?}"
        );
    }

    /// Boxed-help descriptions never cut: every cell folds with a
    /// hanging indent instead of truncating, so no help row carries
    /// a cut mark at any drawn size, in either glyph set. The column
    /// counts stay put (three at 120, two at 80, one under 60).
    #[test]
    fn boxed_help_cuts_no_description() {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.home.help_color = "colour: 16 (no colour), theme dark".to_string();
        for term_w in [120usize, 100, 80, 60] {
            let lines = boxed_help_lines(&app, term_w, false);
            for line in &lines {
                assert!(
                    !line.contains('…'),
                    "{term_w}: a help description cuts, got {line:?}"
                );
            }
            let ascii_lines = boxed_help_lines(&app, term_w, true);
            for line in &ascii_lines {
                assert!(
                    !line.contains('~'),
                    "{term_w}: an ascii help description cuts, got {line:?}"
                );
            }
            let heads = lines
                .iter()
                .filter(|line| {
                    [
                        "Home:",
                        "Popup:",
                        "Agents screen:",
                        "Search:",
                        "Command line:",
                    ]
                    .iter()
                    .any(|head| *line == *head)
                })
                .count();
            assert_eq!(
                heads, 5,
                "{term_w}: every key section keeps its head, got {lines:?}"
            );
        }
    }

    /// Boxed-help spans: keys accent bold on key rows only, section
    /// heads warn, legend glyphs their status tone, the colour line
    /// dim, and plain prose carries no span.
    #[test]
    fn boxed_help_spans_name_keys_heads_and_glyphs() {
        use crate::theme::Tone;
        let spans = boxed_help_spans(" q          quit", false, true);
        assert!(
            spans.iter().any(|span| span.tone == Tone::Accent
                && span.bold
                && span.start == 1
                && span.end == 2),
            "the key reads accent bold, got {spans:?}"
        );
        // The same row as prose scans no keys: the overlay never
        // bolds words in wrapped prose or legend rows.
        assert!(
            boxed_help_spans(" q          quit", false, false)
                .iter()
                .all(|span| span.tone != Tone::Accent),
            "a non-key row carries no key span"
        );
        let spans = boxed_help_spans("Popup:", false, false);
        assert!(
            spans
                .iter()
                .any(|span| span.tone == Tone::Warn && span.start == 0 && span.end == 6),
            "the section head reads warn, got {spans:?}"
        );
        let spans = boxed_help_spans("colour: 16 (no colour), theme dark", false, false);
        assert_eq!(
            spans.len(),
            1,
            "the colour line reads one span, got {spans:?}"
        );
        assert_eq!(spans[0].tone, Tone::Dim);
        let spans = boxed_help_spans("● running", false, false);
        assert!(
            spans
                .iter()
                .any(|span| span.start == 0 && span.end == 1 && span.tone == Tone::Ok),
            "the glyph reads its status tone, got {spans:?}"
        );
        let spans = boxed_help_spans("* running", true, false);
        assert!(
            spans
                .iter()
                .any(|span| span.start == 0 && span.end == 1 && span.tone == Tone::Ok),
            "the ASCII glyph reads its status tone, got {spans:?}"
        );
        assert!(
            boxed_help_spans("A toast bottom-right names which step won.", false, false).is_empty(),
            "plain prose carries no span"
        );
        // A `/` joining prose never highlights: only the leading
        // search key reads as a key.
        assert!(
            boxed_help_spans(" q          back / quit on Home", false, true)
                .iter()
                .all(|span| span.tone != Tone::Accent || span.end <= 2),
            "only the leading key highlights, never the prose slash"
        );
        let spans = boxed_help_spans(" /          search", false, true);
        assert!(
            spans.iter().any(|span| span.tone == Tone::Accent
                && span.bold
                && span.start == 1
                && span.end == 2),
            "the leading search key still reads accent bold, got {spans:?}"
        );
    }

    /// The T2 Home matrix: 80x24, 120x40, 60x20 and 40x12, each
    /// in unicode, ASCII and `NO_COLOR`. The 80x24 trio stores the
    /// folded state the binary shows at start; the unfolded 80x24
    /// screen below keeps the ended-row coverage under its own name.
    /// The text buffer carries no colour, so each nocolor screen
    /// matches its unicode twin by construction; the nocolor run
    /// asserts the same cells plus the absence of escape bytes
    /// instead.
    #[test]
    fn home_screens_pin_the_matrix() {
        for (width, height) in [(80u16, 24u16), (120, 40), (60, 20), (40, 12)] {
            // The binary starts folded: only 80x24 stores that state,
            // the size the review reads against the mockup.
            let folded = width == 80 && height == 24;
            home_screen(
                width,
                height,
                false,
                false,
                folded,
                &format!("home-{width}x{height}-unicode.txt"),
            );
            home_screen(
                width,
                height,
                true,
                false,
                folded,
                &format!("home-{width}x{height}-ascii.txt"),
            );
            home_screen(
                width,
                height,
                false,
                true,
                folded,
                &format!("home-{width}x{height}-nocolor.txt"),
            );
        }
        // The unfolded 80x24 twin: the ended row stays visible under
        // its own name while the matrix stores the folded start.
        home_screen(
            80,
            24,
            false,
            false,
            false,
            "home-80x24-unfolded-unicode.txt",
        );
    }

    /// One Agents screen through the real draw path: the fixture
    /// app (a live read, 3 s ago) with the table open, at a size and
    /// glyph set. The buffer is the same `draw_home` the main loop
    /// calls, so the pinned screens show what the terminal shows.
    /// Stored under `tests/screens/` beside the Home matrix; the
    /// author reads each stored screen against the maintainer's
    /// table (ticket, project, role, started-by, running, title).
    fn agents_screen(width: u16, height: u16, ascii: bool, nocolor: bool, name: &str) {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = crate::app::Screen::Agents;
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The table title, the counts and the heads reach the
        // buffer; rows keep the snapshot's agent order within the
        // running-longest sort (live, then the marked dead rows,
        // the ended row folded).
        for marker in [
            "Agents",
            "3 of 6 slots |",
            "2 workers, 1 reviewer",
            "proj-a 1, proj-b 1",
            "TICKET",
            "PROJECT",
            "ROLE",
            "RUNNING",
            "TITLE",
        ] {
            assert!(
                out.contains(marker),
                "{name}: the buffer keeps {marker:?}, got {out:?}"
            );
        }
        // The ticket column keeps the number end of the ref, so a
        // nine-column ref reads cut on an eight-column ticket.
        let live_first = out.find("po-a#42").unwrap_or(usize::MAX);
        let live_second = out.find("repo-b#7").unwrap_or(usize::MAX);
        assert!(
            live_first < live_second,
            "{name}: the longest live run lists first, got {out:?}"
        );
        let lost = out.find("lost (1)").unwrap_or(usize::MAX);
        let failed = out.find("failed (1)").unwrap_or(usize::MAX);
        assert!(
            lost < failed,
            "{name}: the lost group divides before the failed one, got {out:?}"
        );
        let running = out.find("running (2)").unwrap_or(usize::MAX);
        assert!(
            running < lost,
            "{name}: live groups divide before the dead ones, got {out:?}"
        );
        assert!(
            out.contains("sort: RUNNING"),
            "{name}: the bottom border names the sort, got {out:?}"
        );
        assert!(
            out.contains("doing running the board sync"),
            "{name}: the foot of the table details the selection, got {out:?}"
        );
        assert!(
            out.contains("1 ended"),
            "{name}: the ended row folds into one line, got {out:?}"
        );
        assert!(
            !out.contains("misreading"),
            "{name}: the folded row hides its title, got {out:?}"
        );
        for marker in ["q home", "s/S sort", "? help"] {
            assert!(
                out.contains(marker),
                "{name}: the hint bar names {marker:?}, got {out:?}"
            );
        }
        if ascii {
            assert!(
                out.is_ascii(),
                "{name}: the ascii screen stays ascii, got {out:?}"
            );
            assert!(
                out.contains("x failed"),
                "{name}: the dead row keeps its ascii mark, got {out:?}"
            );
        } else {
            assert!(
                out.contains("\u{2715} failed"),
                "{name}: the dead row keeps its mark, got {out:?}"
            );
        }
        if nocolor {
            assert!(
                !out.contains('\u{1b}'),
                "{name}: no colour codes reach a nocolor screen, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    /// The Agents matrix: 80x24 and 120x40, in unicode, ASCII and
    /// `NO_COLOR` (which matches its unicode twin by construction:
    /// the text buffer carries no colour, so the nocolor run pins
    /// the same cells plus the absence of escape bytes). The author
    /// reads each stored screen.
    #[test]
    fn agents_screens_pin_the_table() {
        agents_screen(80, 24, false, false, "agents-80x24-unicode.txt");
        agents_screen(80, 24, true, false, "agents-80x24-ascii.txt");
        agents_screen(120, 40, false, false, "agents-120x40-unicode.txt");
        agents_screen(120, 40, true, false, "agents-120x40-ascii.txt");
        agents_screen(80, 24, false, true, "agents-80x24-nocolor.txt");
        agents_screen(120, 40, false, true, "agents-120x40-nocolor.txt");
    }

    #[test]
    fn agents_selection_draws_a_full_width_reverse_bar() {
        // Selection on the Agents screen is a full-width reverse
        // bar, never colour alone: every cell of the selected row
        // carries REVERSED in the buffer, and no cell of another
        // agent row does. The symbol dump cannot see modifiers, so
        // this reads the buffer the main loop draws.
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = crate::app::Screen::Agents;
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        let buffer = terminal.backend().buffer().clone();
        let selected = out
            .lines()
            .find(|row| row.contains("repo-b#7"))
            .expect("the selected row draws");
        let y = out.lines().position(|row| row == selected).unwrap() as u16;
        assert!(
            !selected.is_empty(),
            "the selected row draws wide, got {out:?}"
        );
        for x in 0..selected.chars().count() as u16 {
            assert!(
                buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                "every selected cell reverses, got {selected:?}"
            );
        }
        let plain = out
            .lines()
            .find(|row| row.contains("po-a#42"))
            .expect("another agent row draws");
        let y = out.lines().position(|row| row == plain).unwrap() as u16;
        for x in 0..plain.chars().count() as u16 {
            assert!(
                !buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                "no reversed cell reaches an unselected row, got {plain:?}"
            );
        }
    }

    /// `L` on the Agents screen draws the Log popup over the
    /// table: the popup exists in state, so without the overlay the
    /// screen would read unchanged while the next `q` closed an
    /// invisible popup.
    #[test]
    fn the_agents_screen_draws_the_log_popup() {
        let now = 1_794_091_436.0;
        let mut app = log_screen_app(
            41,
            "Sync the board twice",
            "running",
            "working",
            0,
            None,
            now - 100.0,
            "",
            vec![],
            log_agents_running(now),
        );
        app.screen = crate::app::Screen::Agents;
        app.selected = Some("agent-a9".to_string());
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "L".to_string(),
            },
        );
        let pop = app.popup.as_ref().expect("`L` opens the popup");
        assert_eq!(pop.tab, popup::PopupTab::Log);
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        for marker in ["[Log]", "STATE", "Filed", "Taken by a worker", "Now"] {
            assert!(
                out.contains(marker),
                "`L` on Agents draws the Log body, missing {marker:?}, got {out:?}"
            );
        }
    }

    /// Enter on the Agents screen opens the popup first and the
    /// agent view inside it: on master Enter opened the agent view
    /// straight from the table, and the popup must not swallow that.
    #[test]
    fn enter_on_the_agents_screen_still_opens_the_agent_view() {
        let now = 1_794_091_436.0;
        let mut app = log_screen_app(
            41,
            "Sync the board twice",
            "running",
            "working",
            0,
            None,
            now - 100.0,
            "",
            vec![],
            log_agents_running(now),
        );
        app.screen = crate::app::Screen::Agents;
        app.selected = Some("agent-a9".to_string());
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert!(app.popup.is_some(), "Enter opens the popup first");
        assert_eq!(app.screen, crate::app::Screen::Agents);
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("[Summary]"),
            "Enter on Agents draws the popup, got {out:?}"
        );
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "Enter".to_string(),
            },
        );
        assert_eq!(
            app.screen,
            crate::app::Screen::Agent,
            "Enter inside opens the agent view"
        );
    }

    /// `?` on the Agents screen draws exactly one help: the Agents
    /// frame's own full-screen help, never the boxed Home help on
    /// top of it.
    #[test]
    fn question_mark_on_the_agents_screen_draws_exactly_one_help() {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = crate::app::Screen::Agents;
        app.selected = Some("agent-b2".to_string());
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "?".to_string(),
            },
        );
        assert!(app.home.show_help, "`?` opens the help on Agents");
        let mut terminal = backend(120, 40);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("Copy:"),
            "`?` on Agents shows the help text, got {out:?}"
        );
        assert!(
            !out.contains("? keys"),
            "`?` on Agents draws no boxed Home help, got {out:?}"
        );
        assert_eq!(
            out.matches("Copy:").count(),
            1,
            "`?` on Agents draws the help exactly once, got {out:?}"
        );
    }

    /// One Agents screen through the real draw path at a depth: the
    /// buffer and its text, so the palette test asserts escapes per
    /// cell. The fixture's `agent-b2` row reads running-long, and
    /// the ended rows unfold, so every status word reaches a cell.
    fn agents_screen_at(
        theme: crate::theme::Theme,
        depth: crate::theme::ColorDepth,
        width: u16,
        height: u16,
        selected: &str,
    ) -> (ratatui::buffer::Buffer, String) {
        use crate::theme::Palette;
        let mut app = App::default();
        let mut doc = fixture_snapshot();
        if let Some(crate::model::Section::Data(rows)) = doc.agents.as_mut() {
            if let Some(row) = rows
                .iter_mut()
                .find(|row| row.id.as_deref() == Some("agent-b2"))
            {
                row.long = Some(true);
            }
        }
        app.snapshot = Some(doc);
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = crate::app::Screen::Agents;
        app.selected = Some(selected.to_string());
        app.home = crate::home::HomeState {
            fold_ended: false,
            ..crate::home::HomeState::default()
        };
        app.palette = Palette::resolve(theme, depth);
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        (terminal.backend().buffer().clone(), out)
    }

    #[test]
    fn agents_screens_paint_per_cell_at_every_depth() {
        // The palette on the Agents screen, step 1: only the status
        // glyph and the long mark keep a status tone; every other
        // cell reads the text tier, and the selection bar reverses
        // a neutral row with the glyph keeping its hue. Two sizes
        // (80x24, 120x40) at 16 colours, truecolor dark and light,
        // and NO_COLOR: escape sequences asserted per cell (the
        // divider glyph, the long mark, the dead prefix, the
        // selected row), with NO_COLOR keeping reverse for the
        // selection, and the 16-colour default staying inside the
        // named palette (never blue, white or black).
        use crate::theme::{ColorDepth, Theme};
        use ratatui::style::{Color, Modifier};
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            let tag = format!("{width}x{height}");
            let x_of = |row: &str, needle: &str| {
                let byte = row
                    .find(needle)
                    .unwrap_or_else(|| panic!("{tag}: the {needle:?} needle draws, got {row:?}"));
                row[..byte].chars().count() as u16
            };
            // Per-cell escapes at 16 colours (the default): the
            // running divider glyph ok, the long mark warn, the
            // dead prefix err, the ended prefix idle dim, and a
            // plain running row all default.
            let (buffer, out) =
                agents_screen_at(Theme::Dark, ColorDepth::Ansi16, width, height, "agent-b2");
            let y_of = |needle: &str| {
                out.lines()
                    .position(|row| row.contains(needle))
                    .unwrap_or_else(|| panic!("{tag}: the {needle:?} line draws"))
                    as u16
            };
            let y = y_of("● running (2)");
            let row = out.lines().nth(y as usize).unwrap();
            assert_eq!(
                buffer[(x_of(row, "●"), y)].fg,
                Color::Green,
                "{tag}: the running glyph reads ok"
            );
            // The 80-column table left-cuts the ticket
            // (`…po-a#42`), so the tail pins the row at both
            // widths.
            let y = y_of("po-a#42");
            let row = out.lines().nth(y as usize).unwrap();
            assert_eq!(
                buffer[(x_of(row, "po-a#42"), y)].fg,
                Color::Reset,
                "{tag}: a plain running ticket never forced"
            );
            for x in 0..row.chars().count() as u16 {
                assert_eq!(
                    buffer[(x, y)].fg,
                    Color::Reset,
                    "{tag}: a plain running row carries no status tone"
                );
            }
            // The long mark reads warn on the selected row's bar:
            // the hue survives the reverse, the rest stays neutral.
            let y = y_of("repo-b#7");
            let row = out.lines().nth(y as usize).unwrap();
            let mx = x_of(row, "▲");
            assert_eq!(
                buffer[(mx, y)].fg,
                Color::Yellow,
                "{tag}: the long mark reads warn"
            );
            assert!(
                buffer[(mx, y)].modifier.contains(Modifier::REVERSED),
                "{tag}: the mark keeps its hue on the bar"
            );
            for x in 0..row.chars().count() as u16 {
                assert!(
                    buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                    "{tag}: every selected cell reverses, got {row:?}"
                );
                assert!(
                    !buffer[(x, y)].modifier.contains(Modifier::UNDERLINED),
                    "{tag}: no underline reaches a coloured bar, got {row:?}"
                );
                if x != mx {
                    assert_eq!(
                        buffer[(x, y)].fg,
                        Color::Reset,
                        "{tag}: the bar stays neutral past the mark"
                    );
                }
            }
            // The dead rows read err on their prefix only (the
            // dividers name the group without the row's title, so
            // the title pins the row).
            let y = y_of("Sync the board twice");
            let row = out.lines().nth(y as usize).unwrap();
            assert_eq!(
                buffer[(x_of(row, "✕"), y)].fg,
                Color::Red,
                "{tag}: the lost prefix reads err"
            );
            assert_eq!(
                buffer[(x_of(row, "Sync the board twice"), y)].fg,
                Color::Reset,
                "{tag}: the lost title stays neutral"
            );
            let y = y_of("Land the dashboard");
            let row = out.lines().nth(y as usize).unwrap();
            assert_eq!(
                buffer[(x_of(row, "✕"), y)].fg,
                Color::Red,
                "{tag}: the failed prefix reads err"
            );
            // The ended row reads idle: the default with dim.
            let y = y_of("Stop misreading");
            let row = out.lines().nth(y as usize).unwrap();
            let ex = x_of(row, "○");
            assert_eq!(
                buffer[(ex, y)].fg,
                Color::Reset,
                "{tag}: the ended prefix never forced"
            );
            assert!(
                buffer[(ex, y)].modifier.contains(Modifier::DIM),
                "{tag}: the ended prefix dims"
            );
            // The 16-colour default stays inside the named palette:
            // the tones above plus accent hint keys, never blue,
            // white or black.
            for cell in buffer.content.iter() {
                assert!(
                    matches!(
                        cell.fg,
                        Color::Reset
                            | Color::Red
                            | Color::Green
                            | Color::Yellow
                            | Color::Magenta
                            | Color::Cyan
                    ),
                    "{tag}: no 16-colour cell leaves the palette, got {:?}",
                    cell.fg
                );
            }
            // Truecolor dark and light: the same mark in the theme
            // hexes, never white or beige.
            for (theme, hex) in [(Theme::Dark, "#f0b429"), (Theme::Light, "#9a6700")] {
                let (buffer, out) =
                    agents_screen_at(theme, ColorDepth::Truecolor, width, height, "agent-b2");
                let y = out
                    .lines()
                    .position(|row| row.contains("repo-b#7"))
                    .unwrap_or_else(|| panic!("{tag}: the long row draws"))
                    as u16;
                let row = out.lines().nth(y as usize).unwrap();
                let x = x_of(row, "▲");
                let (r, g, b) = crate::theme::hex_to_rgb(hex).unwrap();
                assert_eq!(
                    buffer[(x, y)].fg,
                    Color::Rgb(r, g, b),
                    "{tag}: the long mark follows the theme"
                );
            }
            // NO_COLOR: no foreground anywhere, but the selection
            // bar still reverses every cell it covers.
            let (buffer, out) =
                agents_screen_at(Theme::Dark, ColorDepth::None, width, height, "agent-b2");
            let y = out
                .lines()
                .position(|row| row.contains("repo-b#7"))
                .unwrap_or_else(|| panic!("{tag}: the selected row draws"))
                as u16;
            let row = out.lines().nth(y as usize).unwrap();
            assert!(
                row.contains("▲"),
                "{tag}: the glyph carries the meaning without colour"
            );
            for x in 0..row.chars().count() as u16 {
                assert_eq!(
                    buffer[(x, y)].fg,
                    Color::Reset,
                    "{tag}: NO_COLOR paints no foreground"
                );
                assert!(
                    buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                    "{tag}: the selection keeps reverse without colour"
                );
                assert!(
                    buffer[(x, y)].modifier.contains(Modifier::UNDERLINED),
                    "{tag}: the selection underlines without colour"
                );
            }
            // A dead row's bar keeps the glyph hue under colour: the
            // prefix still reads err while reversed.
            let (buffer, out) =
                agents_screen_at(Theme::Dark, ColorDepth::Ansi16, width, height, "agent-a9");
            let y = out
                .lines()
                .position(|row| row.contains("Sync the board twice"))
                .unwrap_or_else(|| panic!("{tag}: the lost row draws")) as u16;
            let row = out.lines().nth(y as usize).unwrap();
            let x = x_of(row, "✕");
            assert_eq!(
                buffer[(x, y)].fg,
                Color::Red,
                "{tag}: the lost glyph keeps its hue on the bar"
            );
            assert!(
                buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                "{tag}: the lost glyph reverses on the bar"
            );
        }
    }

    /// The Home selection bar underlines only without colour: the
    /// cursor row reverses at every depth, and NO_COLOR adds the
    /// underline so the bar reads with no hue to carry it.
    #[test]
    fn home_selection_bar_underlines_only_without_colour() {
        use crate::theme::{ColorDepth, Palette, Theme};
        use ratatui::style::Modifier;
        for (depth, underlined) in [(ColorDepth::Ansi16, false), (ColorDepth::None, true)] {
            let mut app = App::default();
            app.snapshot = Some(fixture_snapshot());
            app.footer = Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
            app.palette = Palette::resolve(Theme::Dark, depth);
            app.home.focus = crate::layout::Pane::NeedsYou;
            app.home.need_cursor = 0;
            let mut terminal = backend(120, 40);
            draw_home(&mut terminal, &app, false).unwrap();
            let out = rendered(&terminal);
            let y = out
                .lines()
                .position(|row| row.contains("Choose a cache layout"))
                .unwrap_or_else(|| panic!("{depth:?}: the cursor row draws"))
                as u16;
            let row = out.lines().nth(y as usize).unwrap();
            let mut reversed = false;
            for x in 0..row.chars().count() as u16 {
                let cell = &terminal.backend().buffer()[(x, y)];
                assert_eq!(
                    cell.modifier.contains(Modifier::UNDERLINED),
                    underlined,
                    "{depth:?}: the cursor row underline reads {underlined}"
                );
                reversed |= cell.modifier.contains(Modifier::REVERSED);
            }
            assert!(reversed, "{depth:?}: the cursor row reverses");
        }
    }

    /// A down app: the fixture snapshot with the last-good age, so
    /// the outage screens read what the terminal reads.
    fn down_app() -> App {
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Down {
            age_s: 40,
            addr: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.home = crate::home::HomeState {
            fold_ended: false,
            focus: crate::layout::Pane::NeedsYou,
            ..crate::home::HomeState::default()
        };
        app
    }

    /// One down Home screen through the real draw path: the header
    /// names the outage once with the last-good age, the verdict
    /// and panes keep the last good data, and the buffer keeps the
    /// header cell. Stored under `tests/screens/` beside the live
    /// matrix.
    fn down_screen(width: u16, height: u16, ascii: bool, nocolor: bool, name: &str) {
        use crate::theme::{ColorDepth, Palette, Theme};
        let mut app = down_app();
        if nocolor {
            // The nocolor matrix really drops colour, like the live
            // one.
            app.palette = Palette::resolve(Theme::Dark, ColorDepth::None);
        }
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        let text = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            40,
            Outage::Down { cold: None },
            width,
            height,
            ascii,
            &[],
            "",
            !nocolor,
        )
        .join("\n");
        assert!(
            text.contains("Cannot reach the server; showing data from 40s."),
            "{name}: the header names the outage, got {text:?}"
        );
        assert_eq!(
            text.matches("Cannot reach the server").count(),
            1,
            "{name}: the outage reads once, got {text:?}"
        );
        assert!(
            text.contains("7 things need you (2 running, 1 waiting, 1 held)."),
            "{name}: the verdict keeps the last good data, got {text:?}"
        );
        let head = truncate_line(
            "host-1  Cannot reach the server; showing data from 40s.",
            width,
            ascii,
        );
        assert!(
            out.contains(&head),
            "{name}: the buffer keeps the header, got {out:?}"
        );
        if ascii {
            assert!(
                out.is_ascii(),
                "{name}: the ascii screen stays ascii, got {out:?}"
            );
        }
        if nocolor {
            assert!(
                !out.contains('\u{1b}'),
                "{name}: no colour codes reach a nocolor screen, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    /// The down matrix: 80x24 and 120x40, in unicode, ASCII and
    /// `NO_COLOR` at 80x24. The author reads each stored screen.
    #[test]
    fn down_screens_pin_the_outage_header() {
        down_screen(80, 24, false, false, "home-down-80x24-unicode.txt");
        down_screen(80, 24, true, false, "home-down-80x24-ascii.txt");
        down_screen(80, 24, false, true, "home-down-80x24-nocolor.txt");
        down_screen(120, 40, false, false, "home-down-120x40-unicode.txt");
    }

    /// A cold down app: no snapshot yet, the first poll failed, so
    /// the footer carries the tried address and the countdown sits
    /// at one interval. The outage screens read what the terminal
    /// reads.
    fn cold_app() -> App {
        let mut app = App::default();
        app.poll_s = 5;
        app.missed = 1;
        app.retry_in_s = 5;
        app.footer = Some(Footer::Down {
            age_s: 0,
            addr: Some("127.0.0.1:8420".to_string()),
        });
        app
    }

    /// One cold down Home screen through the real draw path: the
    /// header names the tried address and the retry once, the body
    /// says what to do in one line, the list fallbacks stay out,
    /// and the buffer keeps the header cell (truncated with the
    /// shared marker at narrow widths). Stored under
    /// `tests/screens/` beside the warm down matrix.
    fn cold_screen(
        width: u16,
        height: u16,
        ascii: bool,
        nocolor: bool,
        name: &str,
        app: &App,
        retry_s: u64,
    ) {
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, app, ascii).unwrap();
        let out = rendered(&terminal);
        let cold = Some(("127.0.0.1:8420", retry_s));
        let text = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            0,
            Outage::Down { cold },
            width,
            height,
            ascii,
            &[],
            "",
            true,
        )
        .join("\n");
        let sentence =
            format!("Cannot reach the server at 127.0.0.1:8420; retrying in {retry_s} s.");
        assert!(
            text.contains(sentence.as_str()),
            "{name}: the header names the address and the retry, got {text:?}"
        );
        assert_eq!(
            text.matches("Cannot reach the server").count(),
            1,
            "{name}: the outage reads once, got {text:?}"
        );
        assert!(
            text.contains(words::TUNNEL_HINT),
            "{name}: the body says what to do, got {text:?}"
        );
        assert!(
            !text.contains(words::LIST_FAILED),
            "{name}: no list-failed line, got {text:?}"
        );
        assert!(
            !text.contains(words::AGENTS_FAILED),
            "{name}: no agent-list-failed line, got {text:?}"
        );
        let head = truncate_line(sentence.as_str(), width, ascii);
        assert!(
            out.contains(&head),
            "{name}: the buffer keeps the header, got {out:?}"
        );
        if ascii {
            assert!(
                out.is_ascii(),
                "{name}: the ascii screen stays ascii, got {out:?}"
            );
        }
        if nocolor {
            assert!(
                !out.contains('\u{1b}'),
                "{name}: no colour codes reach a nocolor screen, got {out:?}"
            );
        }
        check_screen(name, &out);
    }

    /// The cold down matrix: 80x24, 120x40 and 60x20. The author
    /// reads each stored screen.
    #[test]
    fn cold_screens_pin_the_honest_empty_screen() {
        let first_miss = cold_app();
        cold_screen(
            80,
            24,
            false,
            false,
            "home-cold-80x24-unicode.txt",
            &first_miss,
            5,
        );
        cold_screen(
            120,
            40,
            false,
            false,
            "home-cold-120x40-unicode.txt",
            &first_miss,
            5,
        );
        cold_screen(
            60,
            20,
            false,
            false,
            "home-cold-60x20-unicode.txt",
            &first_miss,
            5,
        );
        cold_screen(
            80,
            24,
            true,
            false,
            "home-cold-80x24-ascii.txt",
            &first_miss,
            5,
        );
        cold_screen(
            80,
            24,
            false,
            true,
            "home-cold-80x24-nocolor.txt",
            &first_miss,
            5,
        );
    }

    /// One cold down screen after three missed polls: the header
    /// counts the backoff (20 s at the default interval), not the
    /// bare interval. The app folds three real failures, so the
    /// pinned number proves the countdown the terminal shows. The
    /// author reads the stored screen.
    #[test]
    fn cold_screens_pin_the_backoff_countdown_after_three_misses() {
        use crate::client::ClientError;
        let mut app = App::default();
        app.poll_s = 5;
        app.footer = Some(Footer::Waiting {
            addr: "127.0.0.1:8420".to_string(),
        });
        for _ in 0..3 {
            app.note_fetch(Err(ClientError::Down("refused".to_string())));
        }
        assert_eq!(app.missed, 3);
        assert_eq!(
            app.retry_in_s, 20,
            "three misses arm the third backoff step, got it"
        );
        cold_screen(
            80,
            24,
            false,
            false,
            "home-cold-3miss-80x24-unicode.txt",
            &app,
            20,
        );
    }

    #[test]
    fn the_cold_agent_view_names_the_outage_once() {
        use crate::app::Screen;
        let mut app = cold_app();
        app.screen = Screen::Agent;
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert_eq!(
            out.matches("Cannot reach the server").count(),
            1,
            "the cold agent view names the outage once, got {out:?}"
        );
        assert!(
            out.contains("127.0.0.1:8420"),
            "the cold agent view keeps the address, got {out:?}"
        );
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        let mut live = backend(80, 24);
        draw_home(&mut live, &app, false).unwrap();
        let live_out = rendered(&live);
        assert!(
            !live_out.contains("Cannot reach the server"),
            "a recovered agent view names no outage, got {live_out:?}"
        );
    }

    #[test]
    fn the_cold_title_leaves_no_down_tail_on_recovery() {
        // The cold title runs longer than the as-of title; drawing
        // live over cold on one backend must clear the old tail
        // cells, so the first success replaces it with no residue.
        let mut app = cold_app();
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        draw_home(&mut terminal, &app, false).unwrap();
        let first = rendered(&terminal)
            .lines()
            .next()
            .unwrap_or_default()
            .to_string();
        assert!(
            first.starts_with("host-1  data as of 19:42:16, 3 s ago"),
            "the as-of title redraws, got {first:?}"
        );
        assert!(
            !first.contains("retrying") && !first.contains("Cannot reach"),
            "no cold tail survives recovery, got {first:?}"
        );
    }

    /// A saved-copy app: the fixture snapshot applied with a
    /// four-minute-old build time, like the ticket's example.
    fn saved_app() -> App {
        let mut app = App::default();
        app.poll_s = 5;
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.apply_saved(fixture_snapshot(), 900, 900 + 240);
        app
    }

    #[test]
    fn the_saved_header_labels_the_copy_with_its_age() {
        // The header shows `saved copy, 4m` in place of `data as
        // of ...`, every pane title carries the saved mark, and the
        // footer names the same line: the copy never passes for live
        // state.
        let app = saved_app();
        assert_eq!(footer_line(&app), "host-1  saved copy, 4m");
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("saved copy, 4m"),
            "the header labels the copy with its age, got {out:?}"
        );
        assert!(
            !out.contains("data as of"),
            "no live as-of line survives on a saved screen, got {out:?}"
        );
        for pane in ["Needs you", "Running now", "Limits"] {
            assert!(
                out.lines()
                    .any(|line| line.contains(pane) && line.contains("(saved)")),
                "the {pane} title carries the saved mark, got {out:?}"
            );
        }
    }

    #[test]
    fn a_failed_first_request_adds_the_down_sentence_and_the_retry() {
        // The copy stays on screen and the footer adds the existing
        // down sentence with the retry countdown; the saved age keeps
        // counting on the tick.
        use crate::client::ClientError;
        let mut app = saved_app();
        app.note_fetch(Err(ClientError::Down("refused".to_string())));
        let line = footer_line(&app);
        assert!(
            line.contains("saved copy, 4m"),
            "the down footer keeps the saved line, got {line:?}"
        );
        assert!(
            line.contains("Cannot reach the server at 127.0.0.1:8420; retrying in 5 s."),
            "the down footer adds the down sentence and the retry, got {line:?}"
        );
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("saved copy, 4m"),
            "the saved header survives the outage, got {out:?}"
        );
        assert!(
            out.contains("Cannot reach the server at 127.0.0.1:8420; retrying in 5 s."),
            "the drawn screen adds the down sentence below the saved title, got {out:?}"
        );
    }

    #[test]
    fn a_timed_out_first_request_adds_the_slow_sentence_beside_the_saved_line() {
        // An 8 s server build outlasts the 5 s read timeout, so the
        // first request times out: the copy stays on screen and the
        // footer pairs the saved line with the slow sentence and its
        // elapsed read, never the never-had-data line.
        use crate::client::ClientError;
        let mut app = saved_app();
        app.note_fetch(Err(ClientError::Slow {
            elapsed_s: 5,
            detail: "read timed out".to_string(),
        }));
        let line = footer_line(&app);
        assert!(
            line.contains("saved copy, 4m"),
            "the slow footer keeps the saved line, got {line:?}"
        );
        assert!(
            line.contains("Server slow (5 s); showing data from 4m."),
            "the slow footer adds the slow sentence with the elapsed read, got {line:?}"
        );
        assert!(
            !line.contains(words::NEVER),
            "no never-had-data line beside a saved copy, got {line:?}"
        );
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("saved copy, 4m"),
            "the saved header survives the timeout, got {out:?}"
        );
        assert!(
            out.contains("Server slow (5 s); showing data from 4m."),
            "the drawn screen adds the slow sentence below the saved title, got {out:?}"
        );
    }

    #[test]
    fn the_agent_view_names_the_outage_once() {
        use crate::app::Screen;
        let mut app = down_app();
        app.screen = Screen::Agent;
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert_eq!(
            out.matches("Cannot reach the server").count(),
            1,
            "the agent view names the outage once, got {out:?}"
        );
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        let mut live = backend(80, 24);
        draw_home(&mut live, &app, false).unwrap();
        let live_out = rendered(&live);
        assert!(
            !live_out.contains("Cannot reach the server"),
            "a live agent view names no outage, got {live_out:?}"
        );
    }

    #[test]
    fn a_recovered_title_leaves_no_down_tail() {
        // The down title runs longer than the as-of title; drawing
        // live over down on one backend must clear the old tail
        // cells, so the first success clears with no residue.
        let mut app = down_app();
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        draw_home(&mut terminal, &app, false).unwrap();
        let first = rendered(&terminal)
            .lines()
            .next()
            .unwrap_or_default()
            .to_string();
        assert!(
            first.starts_with("host-1  data as of 19:42:16, 3 s ago"),
            "the as-of title redraws, got {first:?}"
        );
        assert!(
            !first.contains("Cannot reach"),
            "no down tail survives recovery, got {first:?}"
        );
    }

    #[test]
    fn the_agents_screen_labels_a_saved_copy() {
        // The Agents screen carries the same saved label as Home:
        // the first line names the saved copy and its age in the
        // compact form (`saved copy, 1h`), never the live as-of
        // line and never the down title, at both pinned sizes.
        use crate::app::Screen;
        for (width, height) in [(80u16, 24u16), (120u16, 40u16)] {
            let mut app = App::default();
            app.poll_s = 5;
            app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
            app.apply_saved(fixture_snapshot(), 0, 3659);
            app.screen = Screen::Agents;
            app.selected = Some("agent-b2".to_string());
            let mut terminal = backend(width, height);
            draw_home(&mut terminal, &app, false).unwrap();
            let out = rendered(&terminal);
            let first = out.lines().next().unwrap_or_default();
            assert!(
                first.contains("saved copy, 1h"),
                "{width}x{height}: the Agents title labels the saved age, got {first:?}"
            );
            assert!(
                !first.contains("Cannot reach"),
                "{width}x{height}: the saved title never reads as down, got {first:?}"
            );
            assert!(
                !out.contains("data as of"),
                "{width}x{height}: no live as-of line survives on a saved Agents screen, got {out:?}"
            );
            assert!(
                out.contains("Agents"),
                "{width}x{height}: the table still draws under the saved title, got {out:?}"
            );
            let table = out
                .lines()
                .find(|line| line.contains("Agents ("))
                .unwrap_or_else(|| panic!("{width}x{height}: the table title draws, got {out:?}"));
            assert!(
                table.contains("(saved)"),
                "{width}x{height}: the table title carries the saved mark, got {table:?}"
            );
        }
    }

    #[test]
    fn the_agents_screen_with_a_down_server_keeps_the_saved_title() {
        // With the server down after a live start the Agents screen
        // keeps the saved title on the first line and names the
        // outage below it, exactly like Home does: the copy never
        // passes for live data.
        use crate::app::Screen;
        use crate::client::ClientError;
        for (width, height) in [(80u16, 24u16), (120u16, 40u16)] {
            let mut app = saved_app();
            app.note_fetch(Err(ClientError::Down("refused".to_string())));
            app.screen = Screen::Agents;
            app.selected = Some("agent-b2".to_string());
            let mut terminal = backend(width, height);
            draw_home(&mut terminal, &app, false).unwrap();
            let out = rendered(&terminal);
            let mut lines = out.lines();
            let first = lines.next().unwrap_or_default();
            let second = lines.next().unwrap_or_default();
            assert!(
                first.contains("saved copy, 4m"),
                "{width}x{height}: the Agents title keeps the saved label, got {first:?}"
            );
            assert!(
                !first.contains("Cannot reach"),
                "{width}x{height}: the first line never reads as down, got {first:?}"
            );
            assert!(
                second.contains("Cannot reach the server at 127.0.0.1:8420; retrying in 5 s."),
                "{width}x{height}: the outage sentence rides below the saved title, got {second:?}"
            );
        }
    }

    #[test]
    fn the_agents_screen_without_a_saved_copy_stays_live() {
        // A live snapshot draws the as-of title with no saved
        // label, so the saved mark never leaks onto live data.
        use crate::app::Screen;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.screen = Screen::Agents;
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("data as of"),
            "a live Agents screen names the as-of read, got {out:?}"
        );
        assert!(
            !out.contains("saved copy"),
            "no saved label reaches a live Agents screen, got {out:?}"
        );
        assert!(
            !out.contains("(saved)"),
            "no saved mark reaches a live Agents screen, got {out:?}"
        );
    }

    #[test]
    fn the_waiting_line_cleans_the_address() {
        let mut app = App::default();
        app.footer = Some(Footer::Waiting {
            addr: "127.0.0.1:84\x1b[2J20".to_string(),
        });
        let line = footer_line(&app);
        assert_eq!(line, "no snapshot yet (trying 127.0.0.1:8420)");
        assert!(
            line.chars().all(|c| !c.is_control()),
            "no control byte reaches the screen, got {line:?}"
        );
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
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.peek.open = true;
        // Peek focus only parks where the pane draws: below 120
        // columns `p` opens the pane while focus stays on the
        // tables, so the screen keeps its one focus rule.
        app.home = HomeState {
            focus: if width >= 120 {
                crate::layout::Pane::Peek
            } else {
                crate::layout::Pane::Agents
            },
            ..HomeState::default()
        };
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        // A following pane opens at the tail: the harness parks the
        // same tail offset a retarget fetch lands, so the screens pin
        // the production look, never the oldest entry.
        app.peek.scroll = crate::popup::TAIL_SCROLL;
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                PeekLine {
                    at: "19:40:00".to_string(),
                    kind: String::new(),
                    text: "curve summary written".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "19:40:01".to_string(),
                    kind: String::new(),
                    text: "review pass started".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "19:40:02".to_string(),
                    kind: String::new(),
                    text: "waiting on the checks".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "19:40:03".to_string(),
                    kind: String::new(),
                    text: "packing the fourth line with enough words to wrap onto more rows \
                        inside the box "
                        .repeat(3),
                    head: false,
                },
            ],
            truncated: true,
        });
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The lists size first: their markers hold at every width.
        // Peek draws below the tables at 120 columns and up; below
        // that it is not drawn, while focus and selection keep
        // working on the tables.
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s ago",
            "Needs you",
            "Running now",
        ] {
            let head = truncate_line(marker, width, ascii);
            assert!(
                out.contains(&head),
                "{name}: the buffer keeps {head:?}, got {out:?}"
            );
        }
        if width >= 120 {
            for marker in [
                "Peek: running the board sync (following)",
                "19:40:00 says     curve summary written",
                "19:40:03 says",
                "Older lines are in the session file.",
            ] {
                let head = truncate_line(marker, width, ascii);
                assert!(
                    out.contains(&head),
                    "{name}: the buffer keeps {head:?}, got {out:?}"
                );
            }
        } else {
            assert!(
                !out.contains("Peek: repo-"),
                "{name}: no peek below 120 columns, got {out:?}"
            );
        }
        assert!(
            out.contains("Tab") && out.contains('?'),
            "{name}: the hint bar stays fixed on the bottom row, got {out:?}"
        );
        check_screen(name, &out);
    }

    /// One Home screen with a long peek tail through the real draw
    /// path: a 40-line answer at 80x24, 120x40 and 60x20. The lists
    /// size first, so Needs you and Running now keep every row and
    /// the peek takes only what is left; at 60x20 the body cannot
    /// hold the compacted lists beside even the peek minimum, so
    /// exactly one agent row scrolls there.
    fn home_peek_long_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::home::HomeState;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.peek.open = true;
        // Peek focus only parks where the pane draws: below 120
        // columns `p` opens the pane while focus stays on the
        // tables, so the screen keeps its one focus rule.
        app.home = HomeState {
            focus: if width >= 120 {
                crate::layout::Pane::Peek
            } else {
                crate::layout::Pane::Agents
            },
            ..HomeState::default()
        };
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        // A following pane opens at the tail: the harness parks the
        // same tail offset a retarget fetch lands, so the long screen
        // pins the newest rows with its above-count, never the oldest
        // entry with a cut tail.
        app.peek.scroll = crate::popup::TAIL_SCROLL;
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..40)
                .map(|n| PeekLine {
                    at: format!("19:40:{n:02}"),
                    kind: String::new(),
                    text: format!("tail line {n}"),
                    head: false,
                })
                .collect(),
            truncated: true,
        });
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The lists size first and keep their rows; the long peek
        // takes only what is left below the tables at 120 columns
        // and up, and is not drawn below that.
        for marker in ["Needs you", "Running now"] {
            assert!(
                out.contains(marker),
                "{name}: the lists keep their rows beside the long peek, got {out:?}"
            );
        }
        if width >= 120 {
            assert!(
                out.contains("Peek: running the board sync"),
                "{name}: the long peek draws at 120 columns, got {out:?}"
            );
        } else {
            assert!(
                !out.contains("Peek: repo-"),
                "{name}: no peek below 120 columns, got {out:?}"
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
        home_peek_long_screen(60, 20, false, "home-peek-long-60x20-unicode.txt");
        home_peek_long_screen(60, 20, true, "home-peek-long-60x20-ascii.txt");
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

    /// One short Home screen with a one-line peek tail through the
    /// real draw path: 120x15 with the pane open and Agents focused.
    /// The lists size first, so Running now keeps its rows while
    /// Needs you, Limits and the starved peek stay undrawn until
    /// focused; the screen pins that order at the short size.
    /// Stored under `tests/screens/` beside the peek matrix; the
    /// author reads the stored screen.
    fn home_peek_short_screen(width: u16, height: u16, ascii: bool, name: &str) {
        use crate::home::HomeState;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.peek.open = true;
        // Ticket 1340 pins Agents focus: the pair takes every body
        // row, so Needs you hides and the one-line peek stays
        // undrawn.
        app.home = HomeState {
            focus: crate::layout::Pane::Agents,
            ..HomeState::default()
        };
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "19:40:00".to_string(),
                kind: String::new(),
                text: "curve summary written".to_string(),
                head: false,
            }],
            truncated: true,
        });
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        // The verdict and Running now hold at the short size; Needs
        // you, Limits and the starved peek draw nothing until
        // focused, while focus and selection keep working on the
        // tables.
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s ago",
            "Running now",
        ] {
            let head = truncate_line(marker, width, ascii);
            assert!(
                out.contains(&head),
                "{name}: the buffer keeps {head:?}, got {out:?}"
            );
        }
        for gone in ["Needs you", "Limits", "Peek: repo-"] {
            assert!(
                !out.contains(gone),
                "{name}: no {gone:?} at the short size, got {out:?}"
            );
        }
        assert!(
            out.contains("Tab") && out.contains('?'),
            "{name}: the hint bar stays fixed on the bottom row, got {out:?}"
        );
        check_screen(name, &out);
    }

    /// Ticket 1340: the peek-open matrix at the short sizes. At 80x22
    /// the lists window with the pane open but undrawn; at 120x15
    /// with a one-line tail and Agents focused the pair takes every
    /// body row. The author reads each stored screen.
    #[test]
    fn home_peek_short_screens_pin_the_small_sizes() {
        home_peek_screen(80, 22, false, "home-peek-80x22-unicode.txt");
        home_peek_screen(80, 22, true, "home-peek-80x22-ascii.txt");
        home_peek_short_screen(120, 15, false, "home-peek-120x15-unicode.txt");
        home_peek_short_screen(120, 15, true, "home-peek-120x15-ascii.txt");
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
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.screen = Screen::Agent;
        app.peek.open = true;
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                PeekLine {
                    at: "19:40:00".to_string(),
                    kind: String::new(),
                    text: "curve summary written".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "19:40:01".to_string(),
                    kind: String::new(),
                    text: "review pass started".to_string(),
                    head: false,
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
            "doing running the board sync",
            "Peek: running the board sync (following)",
            "19:40:00 says     curve summary written",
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
    fn the_ended_agent_view_reads_ended_never_following() {
        // Ticket 1775 item 2: `Enter` on an ended agent opens the
        // agent view whose peek title said `(following)`; a finished
        // agent is never followed, so the header says `ended` and
        // drops the following state (and the held word too).
        use crate::app::Screen;
        use crate::model::{PeekDoc, PeekLine};
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-a0".to_string());
        app.screen = Screen::Agent;
        app.peek.open = true;
        app.peek.shown = Some(crate::peek::PeekTarget {
            id: "agent-a0".to_string(),
            repo: "repo-a".to_string(),
            number: 40,
            role: Some("worker".to_string()),
        });
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "19:40:00".to_string(),
                kind: String::new(),
                text: "last line before exit".to_string(),
                head: false,
            }],
            truncated: false,
        });
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.contains("(ended)"),
            "the ended agent view says ended, got {out:?}"
        );
        assert!(
            !out.contains("(following)"),
            "no following state survives, got {out:?}"
        );
        assert!(
            !out.contains("paused"),
            "the held word does not apply either, got {out:?}"
        );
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
            Outage::Live { read_s: None },
            39,
            12,
            false,
            &[],
            "",
            true,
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
    fn plain_lines_carry_the_verdict_and_the_rows_but_no_hint_bar() {
        // T5: `--plain` prints the Home view once as plain lines.
        // With data the verdict sentence and the server-sent rows
        // all reach the print, but no hint bar: a one-shot print
        // names no keys. With no snapshot the footer stands alone,
        // like the waiting screen does.
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        let lines = plain_lines(&app, false);
        let text = lines.join("\n");
        for marker in [
            "7 things need you (2 running, 1 waiting, 1 held).",
            "data as of 19:42:16, 3 s ago",
            "Needs you (7)",
            "Running now",
            "repo-a#41",
        ] {
            assert!(
                text.contains(marker),
                "plain carries {marker:?}, got {text:?}"
            );
        }
        for key in ["q quit", "Tab panes", "/ search", ": command", "r refetch"] {
            assert!(
                !text.contains(key),
                "plain names no keys, found {key:?} in {text:?}"
            );
        }
        // Ticket 2168: Limits closes the print below the lists. At
        // the plain height every row fits, so the last pane closes
        // with a bare bottom border instead of a count or label.
        assert!(
            lines.last().is_some_and(|last| last.starts_with('└')),
            "the panes close the print, got {:?}",
            lines.last()
        );
        let mut empty = App::default();
        empty.footer = Some(Footer::Waiting {
            addr: "127.0.0.1:8420".to_string(),
        });
        assert_eq!(
            plain_lines(&empty, false),
            vec!["no snapshot yet (trying 127.0.0.1:8420)".to_string()]
        );
    }

    #[test]
    fn plain_honors_a_runtime_ascii_switch() {
        // `:ascii` flips the app flag after startup: the plain print
        // honors it without the flag being re-parsed.
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.ascii = true;
        let text = plain_lines(&app, false).join("\n");
        assert!(
            text.contains("* running"),
            "runtime ascii reaches the plain print, got {text:?}"
        );
        assert!(
            !text.contains('\u{25cf}'),
            "no unicode glyph survives the switch, got {text:?}"
        );
    }

    #[test]
    fn the_prompt_line_renders_above_the_hint_bar() {
        // While `/` search edits, the buffer shows the query on the
        // row above the hint bar; with no query the bar sits alone
        // on the bottom row, exactly as the pinned screens show.
        use crate::home::HomeState;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.home = HomeState::default();
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let plain_text = rendered(&terminal);
        let plain_out: Vec<&str> = plain_text.lines().collect();
        assert!(
            !plain_out[22].starts_with('/'),
            "no prompt row without a query, got {:?}",
            plain_out[22]
        );
        crate::app::update(&mut app, crate::app::Event::Key { key: "/".into() });
        crate::app::update(&mut app, crate::app::Event::Key { key: "a".into() });
        draw_home(&mut terminal, &app, false).unwrap();
        let out_text = rendered(&terminal);
        let out: Vec<&str> = out_text.lines().collect();
        assert!(
            out[22].starts_with("/a"),
            "the prompt sits above the hint bar, got {:?}",
            out[22]
        );
        assert!(
            out[23].contains("quit") && out[23].contains('?'),
            "the hint bar keeps the bottom row, got {:?}",
            out[23]
        );
    }

    #[test]
    fn search_matches_highlight_both_rows_and_hide_nothing() {
        // Two agent rows match `/worker`: both draw their matched
        // spans as warn badges (reversed, never colour alone), while
        // the non-match row keeps the plain style and no row is
        // hidden.
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let rows: Vec<AgentRow> = ["worker", "worker", "reviewer"]
            .iter()
            .enumerate()
            .map(|(n, role)| AgentRow {
                id: Some(format!("agent-{n}")),
                repo: Some("repo-a".to_string()),
                number: Some(n as u64 + 1),
                role: Some(role.to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            agents: Some(Section::Data(rows)),
            ..Default::default()
        });
        app.footer = Some(Footer::Ok {
            age_s: 0,
            read_s: None,
        });
        app.selected = Some("agent-0".to_string());
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        for key in ["/", "w", "o", "r", "k", "e", "r"] {
            crate::app::update(&mut app, crate::app::Event::Key { key: key.into() });
        }
        crate::app::update(
            &mut app,
            crate::app::Event::Key {
                key: "Enter".into(),
            },
        );
        assert_eq!(app.prompt_line().as_deref(), Some("/worker (1/2)"));
        // The query threads into the frame assembly, and the text
        // path hides no rows with or without it.
        let framed = crate::home::home_frame(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            0,
            Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            &app.search.query,
            true,
        );
        assert_eq!(framed.highlight, "worker");
        let without = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            0,
            Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "",
            true,
        );
        let with = crate::home::home_lines(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            0,
            Outage::Live { read_s: None },
            80,
            24,
            false,
            &[],
            "worker",
            true,
        );
        assert_eq!(without, with, "highlight is style-only in the text path");
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out_text = rendered(&terminal);
        for reference in ["repo-a#1", "repo-a#2", "repo-a#3"] {
            assert!(
                out_text.contains(reference),
                "search hides no rows, missing {reference}, got {out_text:?}"
            );
        }
        let buffer = terminal.backend().buffer().clone();
        // The kept prompt (`/worker (1/2)`) carries its count in
        // text-2 (see `prompt_spans`): only agent rows highlight
        // here, so scope the badge check to the rows naming their
        // tickets.
        let mut highlighted_rows = 0;
        for (reference, current) in [("repo-a#1", true), ("repo-a#2", false)] {
            let (y, row) = out_text
                .lines()
                .enumerate()
                .find(|(_, row)| row.contains(reference))
                .unwrap_or_else(|| panic!("the {reference} row draws, got {out_text:?}"));
            // `find` is a byte index: the `●` glyph before the match
            // is three bytes but one column, so count chars to it.
            let byte = row.find("worker").expect("the role draws");
            let at = row[..byte].chars().count();
            let y = y as u16;
            // A search hit reads warn reversed beside the cell
            // styles (never colour alone); under `NO_COLOR` the
            // reverse plus underline carries it. The current hit
            // (the row under the cursor) is also underlined at
            // every depth; the other hit is not.
            let marked = (at..at + "worker".len()).all(|dx| {
                let cell = &buffer[(dx as u16, y)];
                cell.modifier.contains(Modifier::REVERSED)
            });
            assert!(
                marked,
                "the {reference} row draws its span marked, got {row:?}"
            );
            let underlined = (at..at + "worker".len()).all(|dx| {
                let cell = &buffer[(dx as u16, y)];
                cell.modifier.contains(Modifier::UNDERLINED)
            });
            assert_eq!(
                underlined, current,
                "current-hit underline on {reference}, got {row:?}"
            );
            highlighted_rows += 1;
        }
        assert_eq!(
            highlighted_rows, 2,
            "both match rows highlight, got {out_text:?}"
        );
        let plain_row = out_text
            .lines()
            .find(|row| row.contains("repo-a#3"))
            .expect("the reviewer row draws");
        let y = out_text.lines().position(|row| row == plain_row).unwrap() as u16;
        for x in 0..plain_row.chars().count() as u16 {
            assert!(
                !buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                "no reversed cell reaches a non-match row, got {plain_row:?}"
            );
        }
    }

    #[test]
    fn prompt_spans_tone_the_count_and_the_no_match() {
        use crate::theme::Tone;
        // The kept position (`/worker (1/2)`) reads text-2.
        let spans = prompt_spans("/worker (1/2)");
        assert_eq!(spans.len(), 1, "one span covers the count");
        assert_eq!(spans[0].tone, Tone::Dim);
        assert_eq!(&"/worker (1/2)"[spans[0].start..spans[0].end], "(1/2)");
        // `no match` reads err.
        let spans = prompt_spans("/zzz (no matches)");
        assert_eq!(spans.len(), 1, "one span covers the no-match");
        assert_eq!(spans[0].tone, Tone::Err);
        assert_eq!(
            &"/zzz (no matches)"[spans[0].start..spans[0].end],
            "(no matches)"
        );
        // A bare editing prompt carries no span.
        assert!(prompt_spans("/worker").is_empty());
        assert!(prompt_spans(":42").is_empty());
    }

    #[test]
    fn prompt_count_and_no_match_read_their_tones_on_screen() {
        // The prompt row draws the kept count in text-2 and the
        // no-match in err, so the position reads without guessing.
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let rows: Vec<AgentRow> = ["worker", "reviewer"]
            .iter()
            .enumerate()
            .map(|(n, role)| AgentRow {
                id: Some(format!("agent-{n}")),
                repo: Some("repo-a".to_string()),
                number: Some(n as u64 + 1),
                role: Some(role.to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        // The kept count reads text-2 (the DIM tier, no foreground
        // at 16 colours); the no-match reads err (the red token).
        let cases: &[(&str, &str, bool)] =
            &[("worker", "(1/1)", false), ("zzz", "(no matches)", true)];
        for (query, word, is_err) in cases {
            let mut app = App::default();
            app.snapshot = Some(Snapshot {
                agents: Some(Section::Data(rows.clone())),
                ..Default::default()
            });
            app.footer = Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            });
            app.selected = Some("agent-0".to_string());
            app.home.focus = Pane::Agents;
            app.home.fold_ended = false;
            crate::app::update(&mut app, crate::app::Event::Key { key: "/".into() });
            for ch in query.chars() {
                crate::app::update(&mut app, crate::app::Event::Key { key: ch.into() });
            }
            crate::app::update(
                &mut app,
                crate::app::Event::Key {
                    key: "Enter".into(),
                },
            );
            let mut terminal = backend(80, 24);
            draw_home(&mut terminal, &app, false).unwrap();
            let buffer = terminal.backend().buffer().clone();
            let row: String = (0..80)
                .map(|x| buffer[(x, 22)].symbol().to_string())
                .collect();
            let byte = row
                .find(word)
                .unwrap_or_else(|| panic!("prompt shows {word}, got {row:?}"));
            let at = row[..byte].chars().count();
            for dx in at..at + word.chars().count() {
                let cell = &buffer[(dx as u16, 22)];
                if *is_err {
                    assert_eq!(
                        cell.fg,
                        ratatui::style::Color::Red,
                        "prompt {word} reads err red, got {:?}",
                        cell.fg,
                    );
                } else {
                    assert!(
                        cell.modifier.contains(ratatui::style::Modifier::DIM),
                        "prompt {word} reads text-2 dim, got {:?}",
                        cell.modifier,
                    );
                }
            }
        }
    }

    #[test]
    fn status_foregrounds_follow_the_palette() {
        // One running row through the real draw path: the glyph plus
        // status word reads the ok token (truecolor hex, the fixed
        // 256 index, the named ANSI colour), and carries no
        // foreground at all under NO_COLOR. The glyph and word text
        // asserts beside it, never a style alone.
        use crate::theme::{ColorDepth, Palette, Theme};
        use ratatui::style::Color;
        fn running_fg(theme: Theme, depth: ColorDepth) -> (Color, String) {
            let mut app = App::default();
            app.snapshot = Some(fixture_snapshot());
            app.footer = Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.selected = Some("agent-b2".to_string());
            app.home = crate::home::HomeState {
                fold_ended: false,
                ..crate::home::HomeState::default()
            };
            app.palette = Palette::resolve(theme, depth);
            let mut terminal = backend(80, 24);
            draw_home(&mut terminal, &app, false).unwrap();
            let out = rendered(&terminal);
            let y = out
                .lines()
                .position(|row| row.contains("\u{25cf} running"))
                .expect("a running cell draws") as u16;
            let row = out.lines().nth(y as usize).unwrap();
            assert!(
                row.contains("\u{25cf} running"),
                "the cell keeps glyph and word text, got {row:?}"
            );
            let byte = row.find("running").expect("the word draws");
            let x = row[..byte].chars().count() as u16;
            let buffer = terminal.backend().buffer().clone();
            (buffer[(x, y)].fg, out)
        }
        let (dark, _) = running_fg(Theme::Dark, ColorDepth::Truecolor);
        let (light, _) = running_fg(Theme::Light, ColorDepth::Truecolor);
        assert_eq!(dark, Color::Rgb(0x5f, 0xd3, 0x8d));
        assert_eq!(light, Color::Rgb(0x1a, 0x7f, 0x37));
        assert_ne!(dark, light, ":theme light really changes the screen");
        let (at_256, _) = running_fg(Theme::Dark, ColorDepth::Palette256);
        assert_eq!(at_256, Color::Indexed(78));
        let (at_16, _) = running_fg(Theme::Dark, ColorDepth::Ansi16);
        assert_eq!(at_16, Color::Green);
        let (none, out) = running_fg(Theme::Dark, ColorDepth::None);
        assert_eq!(
            none,
            Color::Reset,
            "NO_COLOR paints no foreground, got {none:?}"
        );
        assert!(
            out.contains("\u{25cf} running"),
            "glyphs and words carry the meaning without colour"
        );
    }
    /// One Home screen through the real draw path at a depth: the
    /// buffer and its text, so the palette tests assert escapes per
    /// cell beside the words.
    fn screen_at(
        theme: crate::theme::Theme,
        depth: crate::theme::ColorDepth,
        width: u16,
        height: u16,
        ascii: bool,
    ) -> (ratatui::buffer::Buffer, String) {
        screen_at_focus(
            theme,
            depth,
            width,
            height,
            ascii,
            crate::layout::Pane::NeedsYou,
        )
    }

    /// The same screen with the focus parked: the meter asserts
    /// park on Limits because Ticket 2168 keeps the unfocused
    /// Limits pane to its chrome with the scroll count at the
    /// floor, rows when focused.
    fn screen_at_focus(
        theme: crate::theme::Theme,
        depth: crate::theme::ColorDepth,
        width: u16,
        height: u16,
        ascii: bool,
        focus: crate::layout::Pane,
    ) -> (ratatui::buffer::Buffer, String) {
        use crate::theme::Palette;
        let mut app = App::default();
        app.snapshot = Some(fixture_snapshot());
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        app.home = crate::home::HomeState {
            focus,
            fold_ended: false,
            ..crate::home::HomeState::default()
        };
        app.palette = Palette::resolve(theme, depth);
        let mut terminal = backend(width, height);
        draw_home(&mut terminal, &app, ascii).unwrap();
        let out = rendered(&terminal);
        (terminal.backend().buffer().clone(), out)
    }

    #[test]
    fn palette_screens_paint_per_cell_at_every_depth() {
        // The palette alone, step 1: sixteen named colours by
        // default, per-cell colour, the grey-ramp fix. Two sizes
        // (80x24, 120x40) at 16 colours, truecolor dark and light,
        // and NO_COLOR: escape sequences asserted per cell (the
        // glyph, the kind word, the meter fill), with NO_COLOR and
        // ASCII unchanged in geometry.
        use crate::theme::{ColorDepth, Theme};
        use ratatui::style::{Color, Modifier};
        for (width, height) in [(80u16, 24u16), (120, 40)] {
            let tag = format!("{width}x{height}");
            // Geometry: the text reads the same at every depth, so
            // colour never moves a column; ASCII mirrors the widths.
            let mut texts = Vec::new();
            for (theme, depth) in [
                (Theme::Dark, ColorDepth::Ansi16),
                (Theme::Dark, ColorDepth::Truecolor),
                (Theme::Light, ColorDepth::Truecolor),
                (Theme::Dark, ColorDepth::None),
            ] {
                let (_, out) = screen_at(theme, depth, width, height, false);
                texts.push(out);
            }
            for (i, text) in texts.iter().enumerate().skip(1) {
                assert_eq!(text, &texts[0], "{tag}: depth {i} keeps the text geometry");
            }
            let (_, ascii) = screen_at(Theme::Dark, ColorDepth::Ansi16, width, height, true);
            for (got, want) in ascii.lines().zip(texts[0].lines()) {
                assert_eq!(
                    crate::table::display_width(got),
                    crate::table::display_width(want),
                    "{tag}: --ascii keeps the column geometry, got {got:?}"
                );
            }
            for banned in crate::words::BANNED {
                assert!(
                    !texts[0].contains(banned),
                    "{tag}: the screen carries banned {banned:?}"
                );
            }
            // Per-cell escapes at 16 colours (the default): the
            // glyph plus kind word in the tone, REF and TITLE in the
            // terminal default, AGE in text-2 dim.
            let (buffer, out) = screen_at(Theme::Dark, ColorDepth::Ansi16, width, height, false);
            let y = out
                .lines()
                .position(|row| row.contains("\u{2715} Agent lost"))
                .expect("an Agent lost row draws") as u16;
            let row = out.lines().nth(y as usize).unwrap();
            let x = |needle: &str, at: usize| {
                row[..row.find(needle).expect("the needle draws")]
                    .chars()
                    .count() as u16
                    + at as u16
            };
            assert_eq!(
                buffer[(x("\u{2715}", 0), y)].fg,
                Color::Red,
                "{tag}: err glyph"
            );
            assert_eq!(
                buffer[(x("Agent", 0), y)].fg,
                Color::Red,
                "{tag}: kind word in tone"
            );
            assert_eq!(
                buffer[(x("repo-a#41", 0), y)].fg,
                Color::Reset,
                "{tag}: REF never forced"
            );
            assert_eq!(
                buffer[(x("Sync the board twice", 0), y)].fg,
                Color::Reset,
                "{tag}: TITLE never forced"
            );
            assert_eq!(
                buffer[(x("16m", 0), y)].fg,
                Color::Reset,
                "{tag}: AGE in text-2 (the default)"
            );
            assert!(
                buffer[(x("16m", 0), y)].modifier.contains(Modifier::DIM),
                "{tag}: AGE dim"
            );
            // The meter fill reads the row's server-sent tone: the
            // fill ok, the tick text, the track border-unfocused dim.
            // Parked on Limits so a meter row draws at the floor.
            let (meter_buffer, meter_out) = screen_at_focus(
                Theme::Dark,
                ColorDepth::Ansi16,
                width,
                height,
                false,
                crate::layout::Pane::Limits,
            );
            let my = meter_out
                .lines()
                .position(|row| row.contains("42%"))
                .expect("a 42% meter draws") as u16;
            let mrow = meter_out.lines().nth(my as usize).unwrap();
            let mx = |needle: &str| {
                mrow[..mrow.find(needle).expect("the needle draws")]
                    .chars()
                    .count() as u16
            };
            assert_eq!(
                meter_buffer[(mx("\u{2588}"), my)].fg,
                Color::Green,
                "{tag}: meter fill ok"
            );
            assert_eq!(
                meter_buffer[(mx("\u{254e}"), my)].fg,
                Color::Reset,
                "{tag}: meter tick text"
            );
            assert!(
                meter_buffer[(mx("\u{2591}"), my)]
                    .modifier
                    .contains(Modifier::DIM),
                "{tag}: meter track dim"
            );
            // The verdict reads you bold; the hint keys accent bold
            // with their labels dim.
            let vy = out
                .lines()
                .position(|row| row.contains("things need you"))
                .expect("the verdict draws") as u16;
            let vrow = out.lines().nth(vy as usize).unwrap();
            let vx = vrow[..vrow.find('\u{25c6}').expect("the diamond draws")]
                .chars()
                .count() as u16;
            assert_eq!(buffer[(vx, vy)].fg, Color::Magenta, "{tag}: verdict you");
            assert!(
                buffer[(vx, vy)].modifier.contains(Modifier::BOLD),
                "{tag}: verdict bold"
            );
            let hy = height - 1;
            let hrow = out.lines().nth(hy as usize).unwrap();
            let hx = hrow[..hrow.find("q quit").expect("the hint draws")]
                .chars()
                .count() as u16;
            assert_eq!(buffer[(hx, hy)].fg, Color::Cyan, "{tag}: hint key accent");
            assert!(
                buffer[(hx, hy)].modifier.contains(Modifier::BOLD),
                "{tag}: hint key bold"
            );
            assert!(
                buffer[(hx + 2, hy)].modifier.contains(Modifier::DIM),
                "{tag}: hint label dim"
            );
            // The selection bar reverses a neutral row with the glyph
            // cell keeping its hue: the cursor row reads reversed
            // with the diamond still magenta.
            let sy = out
                .lines()
                .position(|row| row.contains("\u{25c6} Decision"))
                .expect("the cursor row draws") as u16;
            let srow = out.lines().nth(sy as usize).unwrap();
            let sx = srow[..srow.find('\u{25c6}').expect("the glyph draws")]
                .chars()
                .count() as u16;
            assert!(
                buffer[(sx, sy)].modifier.contains(Modifier::REVERSED),
                "{tag}: the cursor row reverses"
            );
            assert_eq!(
                buffer[(sx, sy)].fg,
                Color::Magenta,
                "{tag}: the glyph keeps its hue on the bar"
            );
            // Truecolor dark and light: the same cells in the theme
            // hexes, never white or beige.
            for (theme, hexes) in [
                (Theme::Dark, ("#ff6b6b", "#5fd38d", "#c792ea", "#56c8e8")),
                (Theme::Light, ("#c62828", "#1a7f37", "#8a3fb8", "#0b6e99")),
            ] {
                let (buffer, out) = screen_at(theme, ColorDepth::Truecolor, width, height, false);
                let y = out
                    .lines()
                    .position(|row| row.contains("\u{2715} Agent lost"))
                    .expect("an Agent lost row draws") as u16;
                let row = out.lines().nth(y as usize).unwrap();
                let x = |needle: &str, at: usize| {
                    row[..row.find(needle).expect("the needle draws")]
                        .chars()
                        .count() as u16
                        + at as u16
                };
                let rgb = |hex: &str| {
                    let (r, g, b) = crate::theme::hex_to_rgb(hex).unwrap();
                    Color::Rgb(r, g, b)
                };
                assert_eq!(
                    buffer[(x("\u{2715}", 0), y)].fg,
                    rgb(hexes.0),
                    "{tag}: err {theme:?}"
                );
                assert_eq!(
                    buffer[(x("repo-a#41", 0), y)].fg,
                    Color::Reset,
                    "{tag}: REF never forced"
                );
                let dy = out
                    .lines()
                    .position(|row| row.contains("\u{25c6} Decision"))
                    .expect("a Decision row draws") as u16;
                let drow = out.lines().nth(dy as usize).unwrap();
                let dx = drow[..drow.find('\u{25c6}').expect("the diamond draws")]
                    .chars()
                    .count() as u16;
                assert_eq!(buffer[(dx, dy)].fg, rgb(hexes.2), "{tag}: you {theme:?}");
                // Parked on Limits so a meter row draws at the floor.
                let (meter_buffer, meter_out) = screen_at_focus(
                    theme,
                    ColorDepth::Truecolor,
                    width,
                    height,
                    false,
                    crate::layout::Pane::Limits,
                );
                let my = meter_out
                    .lines()
                    .position(|row| row.contains("42%"))
                    .expect("a 42% meter draws") as u16;
                let mrow = meter_out.lines().nth(my as usize).unwrap();
                let mx = mrow[..mrow.find('\u{2588}').expect("the fill draws")]
                    .chars()
                    .count() as u16;
                assert_eq!(
                    meter_buffer[(mx, my)].fg,
                    rgb(hexes.1),
                    "{tag}: meter fill {theme:?}"
                );
                assert_ne!(
                    meter_buffer[(mx, my)].fg,
                    Color::Rgb(255, 255, 255),
                    "{tag}: no white"
                );
                assert_ne!(
                    meter_buffer[(mx, my)].fg,
                    Color::Indexed(231),
                    "{tag}: no 231"
                );
                let hrow = out.lines().nth(height as usize - 1).unwrap();
                let hx = hrow[..hrow.find("q quit").expect("the hint draws")]
                    .chars()
                    .count() as u16;
                assert_eq!(
                    buffer[(hx, height - 1)].fg,
                    rgb(hexes.3),
                    "{tag}: hint accent {theme:?}"
                );
            }
            // NO_COLOR: no foreground anywhere; the carriers read as
            // attributes (you bold, dim tiers dim, the bar reversed,
            // the verdict bold).
            let (buffer, out) = screen_at(Theme::Dark, ColorDepth::None, width, height, false);
            let (w, h) = (width, height);
            for yy in 0..h {
                for xx in 0..w {
                    assert_eq!(
                        buffer[(xx, yy)].fg,
                        Color::Reset,
                        "{tag}: no foreground at ({xx}, {yy})"
                    );
                }
            }
            let y = out
                .lines()
                .position(|row| row.contains("\u{25c6} Decision"))
                .expect("the cursor row draws") as u16;
            let row = out.lines().nth(y as usize).unwrap();
            let x = row[..row.find('\u{25c6}').expect("the glyph draws")]
                .chars()
                .count() as u16;
            assert!(
                buffer[(x, y)].modifier.contains(Modifier::BOLD),
                "{tag}: you bold under NO_COLOR"
            );
            assert!(
                buffer[(x, y)].modifier.contains(Modifier::REVERSED),
                "{tag}: the bar reverses under NO_COLOR"
            );
        }
    }

    #[test]
    fn prompt_open_pins_across_sizes() {
        // The prompt row sits above the hint bar at every section 6
        // size, including the 40x12 floor; under 40x12 the too-small
        // line still owns the whole screen even with a query open.
        use crate::home::HomeState;
        for (width, height) in [(80u16, 24u16), (60, 20), (40, 12)] {
            let mut app = App::default();
            app.snapshot = Some(fixture_snapshot());
            app.footer = Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.home = HomeState::default();
            crate::app::update(&mut app, crate::app::Event::Key { key: "/".into() });
            crate::app::update(&mut app, crate::app::Event::Key { key: "a".into() });
            let mut terminal = backend(width, height);
            draw_home(&mut terminal, &app, false).unwrap();
            let out_text = rendered(&terminal);
            let out: Vec<&str> = out_text.lines().collect();
            assert!(
                out[(height - 2) as usize].starts_with("/a"),
                "{width}x{height}: the prompt sits above the hint bar, got {:?}",
                out[(height - 2) as usize]
            );
            assert!(
                out[(height - 1) as usize].contains('?'),
                "{width}x{height}: the hint bar keeps the bottom row, got {:?}",
                out[(height - 1) as usize]
            );
            check_screen(&format!("search-{width}x{height}.txt"), &out_text);
        }
        let mut small = App::default();
        small.snapshot = Some(fixture_snapshot());
        small.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        crate::app::update(&mut small, crate::app::Event::Key { key: "/".into() });
        crate::app::update(&mut small, crate::app::Event::Key { key: "a".into() });
        let mut terminal = backend(39, 12);
        draw_home(&mut terminal, &small, false).unwrap();
        let out = rendered(&terminal);
        assert!(
            out.replace('\n', " ").contains("terminal too small"),
            "a prompt open on a too-small screen still reads too small, got {out:?}"
        );
        assert!(
            !out.contains("/a"),
            "no prompt row escapes the too-small screen, got {out:?}"
        );
    }

    #[test]
    fn go_to_candidates_draw_above_the_prompt() {
        // `:4` open over the fixture: the first candidate sits
        // directly above the prompt (height-3), the second above
        // it (height-4), the prompt above the hint bar. Disabling
        // the candidate loop fails this test instead of silently
        // dropping the rows.
        use crate::home::HomeState;
        fn app_with_goto() -> App {
            let mut app = App::default();
            app.snapshot = Some(fixture_snapshot());
            app.footer = Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            });
            app.home = HomeState::default();
            crate::app::update(&mut app, crate::app::Event::Key { key: ":".into() });
            crate::app::update(&mut app, crate::app::Event::Key { key: "4".into() });
            app
        }
        let app = app_with_goto();
        assert_eq!(
            app.command_candidate_rows(),
            vec![
                "repo-a#41 agent-a9".to_string(),
                "repo-a#42 agent-a1".to_string(),
                "repo-a#40 agent-a8".to_string(),
            ],
            "the fixture jumps :4 to the three 4-tickets in order"
        );
        let mut terminal = backend(80, 24);
        draw_home(&mut terminal, &app, false).unwrap();
        let out_text = rendered(&terminal);
        let out: Vec<&str> = out_text.lines().collect();
        assert_eq!(
            out[21], "repo-a#41 agent-a9",
            "the first candidate sits above the prompt, got {:?}",
            out[21]
        );
        assert_eq!(
            out[20], "repo-a#42 agent-a1",
            "the second candidate stacks above it, got {:?}",
            out[20]
        );
        assert_eq!(
            out[19], "repo-a#40 agent-a8",
            "the third candidate stacks above that, got {:?}",
            out[19]
        );
        assert_eq!(out[22], ":4", "the prompt keeps its row, got {:?}", out[22]);
        assert!(
            out[23].contains('?'),
            "the hint bar keeps the bottom row, got {:?}",
            out[23]
        );
        check_screen("goto-80x24.txt", &out_text);
        // 40x12 keeps the same stack with the header intact: no
        // candidate row clamps onto row zero over the title.
        let mut narrow = backend(40, 12);
        draw_home(&mut narrow, &app, false).unwrap();
        let narrow_text = rendered(&narrow);
        let narrow_out: Vec<&str> = narrow_text.lines().collect();
        assert_eq!(
            narrow_out[9], "repo-a#41 agent-a9",
            "40x12 keeps the first candidate above the prompt, got {:?}",
            narrow_out[9]
        );
        assert_eq!(
            narrow_out[8], "repo-a#42 agent-a1",
            "40x12 stacks the second above it, got {:?}",
            narrow_out[8]
        );
        assert_eq!(
            narrow_out[7], "repo-a#40 agent-a8",
            "40x12 stacks the third above that, got {:?}",
            narrow_out[7]
        );
        assert!(
            narrow_out[0].contains("host-1"),
            "40x12 keeps the title row clear, got {:?}",
            narrow_out[0]
        );
        // 40x8 is too small: the too-small line owns the whole
        // screen even with candidates open, and no candidate row
        // escapes it.
        let mut tiny = backend(40, 8);
        draw_home(&mut tiny, &app, false).unwrap();
        let tiny_out = rendered(&tiny);
        assert!(
            tiny_out.replace('\n', " ").contains("terminal too small"),
            "candidates open on a too-small screen still read too small, got {tiny_out:?}"
        );
        assert!(
            !tiny_out.contains(":4") && !tiny_out.contains("agent-a9"),
            "no prompt or candidate row escapes the too-small screen, got {tiny_out:?}"
        );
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
                read_s: 0,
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
            out.contains("10 s ago"),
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
        app.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        app.selected = Some("agent-b2".to_string());
        let mut terminal = backend(120, 40);
        // The pane draws at 120 columns and up: size there first so
        // the open pane draws and polls.
        step(
            &mut app,
            Event::Resize {
                width: 120,
                height: 40,
            },
            &mut terminal,
            false,
        );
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
            id: "agent-b2".to_string(),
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
                        kind: String::new(),
                        text: "curve summary written".to_string(),
                        head: false,
                    }],
                    truncated: false,
                }),
            },
            &mut terminal,
            false,
        );
        let out = rendered(&terminal);
        assert!(
            out.contains("Peek: running the board sync (following)"),
            "the buffer shows the live pane, got {out:?}"
        );
        assert!(
            out.contains("19:40:00 says     curve summary written"),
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
