//! Theme: dark, light, auto; 16 named colours by default.
//!
//! The terminal owns its token table: one hex per tone per theme at
//! truecolor, one fixed 256-palette index, one named ANSI colour at
//! 16 colours, and a glyph-plus-word-plus-attribute carrier under
//! `NO_COLOR`. It no longer mirrors the web's `tokens.css`, so a
//! web token change can never recolor the terminal. The TUI never
//! sets the terminal's own background and never forces the
//! foreground for body text: `Text` paints no foreground at any
//! depth, so the screen follows the user's light or dark terminal
//! theme under tmux over ssh as well as locally.

use std::time::Duration;

/// The two themes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Theme {
    /// The dark set.
    #[default]
    Dark,
    /// The light set.
    Light,
}

/// Colour depth the terminal offers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ColorDepth {
    /// `NO_COLOR`: no colour at all.
    None,
    /// The 16 named ANSI colours (the default under `auto`).
    #[default]
    Ansi16,
    /// The 256 palette through fixed indices per tone.
    Palette256,
    /// Full RGB.
    Truecolor,
}

/// The semantic tone of one drawn cell: the status hues plus the
/// text tiers and the unfocused border. The draw path maps each tone
/// to a foreground style through the resolved palette, so meaning
/// stays carried by glyphs, words, bold and reverse when the depth
/// is `None`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tone {
    /// Ordinary body text (the terminal default foreground, never
    /// forced).
    Text,
    /// Secondary detail (the `text-2` tier).
    Dim,
    /// Dimmer detail (`why` and `do` labels, the `text-3` tier).
    Faint,
    /// Focused titles and rules, the loop-chip dot.
    Accent,
    /// Needs-you rows.
    You,
    /// The `ok` hue (running rows, limits chips, meters).
    Ok,
    /// Quiet rows.
    Warn,
    /// Lost and failed rows.
    Err,
    /// Ended rows.
    Idle,
    /// Unfocused borders.
    Border,
}

/// One tone's rendering at every depth: the truecolor hex per
/// theme, the fixed 256-palette index per theme, the 16-colour named
/// ANSI colour (`None` paints the terminal default, never a forced
/// white: 16-colour mode never uses ANSI 0, 7, 8 or 15), and the
/// `NO_COLOR` carrier modifiers (the attributes that carry the
/// meaning when no foreground paints).
pub struct ToneDef {
    /// The truecolor hex in the dark theme.
    pub dark_hex: Option<&'static str>,
    /// The truecolor hex in the light theme.
    pub light_hex: Option<&'static str>,
    /// The fixed 256-palette index in the dark theme.
    pub dark_256: Option<u8>,
    /// The fixed 256-palette index in the light theme.
    pub light_256: Option<u8>,
    /// The 16-colour named colour, or `None` for the default.
    pub ansi16: Option<ratatui::style::Color>,
    /// The `NO_COLOR` carrier: attributes beside glyphs and words.
    pub plain: ratatui::style::Modifier,
}

/// The terminal's own token table: dark truecolor / 256, light
/// truecolor / 256, the 16-colour name, and what carries the meaning
/// under `NO_COLOR`. No entry mirrors the web's `tokens.css`.
pub fn tone_def(tone: Tone) -> ToneDef {
    use ratatui::style::{Color, Modifier};
    match tone {
        Tone::Text => ToneDef {
            // Body text is the terminal default foreground, never
            // forced: the screen follows the user's theme.
            dark_hex: None,
            light_hex: None,
            dark_256: None,
            light_256: None,
            ansi16: None,
            plain: Modifier::empty(),
        },
        Tone::Dim => ToneDef {
            dark_hex: Some("#b4b9c2"),
            light_hex: Some("#57606a"),
            dark_256: Some(250),
            light_256: Some(240),
            ansi16: None,
            plain: Modifier::DIM,
        },
        Tone::Faint => ToneDef {
            dark_hex: Some("#8a8f98"),
            light_hex: Some("#6e7781"),
            dark_256: Some(245),
            light_256: Some(243),
            ansi16: None,
            plain: Modifier::DIM,
        },
        Tone::Accent => ToneDef {
            dark_hex: Some("#56c8e8"),
            light_hex: Some("#0b6e99"),
            dark_256: Some(80),
            light_256: Some(24),
            ansi16: Some(Color::Cyan),
            plain: Modifier::BOLD,
        },
        Tone::You => ToneDef {
            dark_hex: Some("#c792ea"),
            light_hex: Some("#8a3fb8"),
            dark_256: Some(177),
            light_256: Some(97),
            ansi16: Some(Color::Magenta),
            plain: Modifier::BOLD,
        },
        Tone::Ok => ToneDef {
            dark_hex: Some("#5fd38d"),
            light_hex: Some("#1a7f37"),
            dark_256: Some(78),
            light_256: Some(29),
            ansi16: Some(Color::Green),
            plain: Modifier::empty(),
        },
        Tone::Warn => ToneDef {
            dark_hex: Some("#f0b429"),
            light_hex: Some("#9a6700"),
            dark_256: Some(214),
            light_256: Some(94),
            ansi16: Some(Color::Yellow),
            plain: Modifier::empty(),
        },
        Tone::Err => ToneDef {
            dark_hex: Some("#ff6b6b"),
            light_hex: Some("#c62828"),
            dark_256: Some(203),
            light_256: Some(160),
            ansi16: Some(Color::Red),
            plain: Modifier::empty(),
        },
        Tone::Idle => ToneDef {
            dark_hex: Some("#8a8f98"),
            light_hex: Some("#6e7781"),
            dark_256: Some(245),
            light_256: Some(243),
            ansi16: None,
            plain: Modifier::DIM,
        },
        Tone::Border => ToneDef {
            dark_hex: Some("#4a5059"),
            light_hex: Some("#c4c9d0"),
            dark_256: Some(239),
            light_256: Some(251),
            ansi16: None,
            plain: Modifier::DIM,
        },
    }
}

/// Every tone in the table, for the coverage tests.
pub const ALL_TONES: [Tone; 10] = [
    Tone::Text,
    Tone::Dim,
    Tone::Faint,
    Tone::Accent,
    Tone::You,
    Tone::Ok,
    Tone::Warn,
    Tone::Err,
    Tone::Idle,
    Tone::Border,
];

/// The one resolved palette every draw path shares: the theme and
/// the depth, both read once at startup and stored in `App`. A
/// `:theme` switch replaces the theme and the next draw resolves
/// from the stored pair again, so no draw path ever reads the
/// environment itself.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Palette {
    /// The active theme.
    pub theme: Theme,
    /// The terminal colour depth.
    pub depth: ColorDepth,
}

impl Default for Palette {
    fn default() -> Self {
        Palette {
            theme: Theme::Dark,
            depth: ColorDepth::Ansi16,
        }
    }
}

impl Palette {
    /// Resolve one palette from the stored pair.
    pub fn resolve(theme: Theme, depth: ColorDepth) -> Self {
        Palette { theme, depth }
    }

    /// The selection-bar style over one tone: a reverse bar,
    /// underlined where no colour reaches. Home rows, Agents rows
    /// and Decision options share it, so the cursor reads the same
    /// at every depth: one helper, never a parallel rule.
    pub fn selected(&self, tone: Tone) -> ratatui::style::Style {
        use ratatui::style::Modifier;
        let mut style = self.style(tone).add_modifier(Modifier::REVERSED);
        if self.depth == ColorDepth::None {
            style = style.add_modifier(Modifier::UNDERLINED);
        }
        style
    }

    /// The search-hit badge: warn reversed, underlined where no
    /// colour reaches. Home and Agents share it, so a hit reads the
    /// same at every depth: one helper, never a parallel rule. The
    /// row holding the current hit adds the underline itself, like
    /// the selection bar does.
    pub fn marked(&self) -> ratatui::style::Style {
        use ratatui::style::Modifier;
        let mut marked = self.style(Tone::Warn).add_modifier(Modifier::REVERSED);
        if self.depth == ColorDepth::None {
            marked = marked.add_modifier(Modifier::UNDERLINED);
        }
        marked
    }

    /// The foreground style for one tone: the token hex as RGB at
    /// truecolor, the fixed index at 256 colours, the named colour
    /// at 16 colours, and no foreground at all under `NO_COLOR`
    /// (the carrier modifiers still apply, beside glyphs and words).
    /// Foreground only: the TUI never paints a background. The `you`
    /// tone draws bold at 16 colours; the dim tiers and the
    /// unfocused border draw dim wherever the depth has no hue for
    /// them.
    pub fn style(&self, tone: Tone) -> ratatui::style::Style {
        use ratatui::style::{Modifier, Style};
        let def = tone_def(tone);
        match self.depth {
            ColorDepth::None => Style::default().add_modifier(def.plain),
            ColorDepth::Ansi16 => {
                let mut style = match def.ansi16 {
                    Some(color) => Style::default().fg(color),
                    None => Style::default(),
                };
                if tone == Tone::You {
                    style = style.add_modifier(Modifier::BOLD);
                }
                if matches!(tone, Tone::Dim | Tone::Faint | Tone::Idle | Tone::Border) {
                    style = style.add_modifier(Modifier::DIM);
                }
                style
            }
            ColorDepth::Palette256 => {
                let index = match self.theme {
                    Theme::Dark => def.dark_256,
                    Theme::Light => def.light_256,
                };
                match index {
                    Some(index) => Style::default().fg(ratatui::style::Color::Indexed(index)),
                    None => Style::default(),
                }
            }
            ColorDepth::Truecolor => {
                let hex = match self.theme {
                    Theme::Dark => def.dark_hex,
                    Theme::Light => def.light_hex,
                };
                match hex.and_then(hex_to_rgb) {
                    Some((r, g, b)) => Style::default().fg(ratatui::style::Color::Rgb(r, g, b)),
                    None => Style::default(),
                }
            }
        }
    }
}

/// The status word to its tone: running reads ok, quiet warns, lost
/// and failed err, ended idle. Unknown words idle too: no reading is
/// nothing to say, never a guess.
pub fn tone_for_status(status: &str) -> Tone {
    match status {
        "running" => Tone::Ok,
        "quiet" => Tone::Warn,
        "lost" | "failed" => Tone::Err,
        "ended" => Tone::Idle,
        _ => Tone::Idle,
    }
}

/// Split a `#rrggbb` token into its channels. `None` for a
/// malformed token instead of a guess.
pub fn hex_to_rgb(hex: &str) -> Option<(u8, u8, u8)> {
    let hex = hex.strip_prefix('#')?;
    if hex.len() != 6 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let channel = |i: usize| u8::from_str_radix(&hex[i..i + 2], 16).ok();
    Some((channel(0)?, channel(2)?, channel(4)?))
}

/// The string environment the colour decision reads: `NO_COLOR`,
/// `COLORTERM` and `COLORFGBG`. Tests build this directly; production
/// reads it once through [`ColorEnv::from_std`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ColorEnv {
    /// The raw `NO_COLOR` value when set.
    pub no_color: Option<String>,
    /// The raw `COLORTERM` value when set.
    pub colorterm: Option<String>,
    /// The raw `COLORFGBG` value when set.
    pub colorfgbg: Option<String>,
}

impl ColorEnv {
    /// Read the colour environment once at startup.
    pub fn from_std() -> Self {
        ColorEnv {
            no_color: std::env::var("NO_COLOR").ok(),
            colorterm: std::env::var("COLORTERM").ok(),
            colorfgbg: std::env::var("COLORFGBG").ok(),
        }
    }
}

/// The terminal background answer: what the OSC 11 query said, or
/// that it said nothing usable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OscAnswer {
    /// The terminal reports a light background.
    Light,
    /// The terminal reports a dark background.
    Dark,
    /// No usable answer (unsupported, timed out, or never asked).
    Unknown,
}

/// The colour decision: the depth, the theme, whether the caller
/// should ask the terminal (OSC 11) before falling back to dark, and
/// the human reason for the `?` help line.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ColorChoice {
    /// The terminal colour depth.
    pub depth: ColorDepth,
    /// The active theme.
    pub theme: Theme,
    /// Whether to run the OSC 11 background query: only true when
    /// the theme is still undecided at a depth where it matters.
    pub query_background: bool,
    /// The human reason (`COLORTERM unset`, `--color 256`, ...).
    pub reason: String,
}

/// Whether `COLORTERM` names truecolor (case-insensitive).
fn colorterm_is_truecolor(value: &str) -> bool {
    matches!(value.trim().to_lowercase().as_str(), "truecolor" | "24bit")
}

/// The theme `COLORFGBG` names, if it names one: a light background
/// (last field above 8, the bright half) picks light, a dark one
/// picks dark, and anything unreadable picks nothing so the caller
/// can ask the terminal next.
pub fn theme_from_colorfgbg(value: Option<&str>) -> Option<Theme> {
    let last = value?.rsplit(';').next()?;
    let bg: u32 = last.trim().parse().ok()?;
    Some(if bg > 8 { Theme::Light } else { Theme::Dark })
}

/// Map a theme name purely over the stored `auto` answer: `dark`
/// and `light` pick directly, `auto` (and anything else) takes the
/// stored value. No environment read happens here.
pub fn resolve_theme(name: &str, auto: Theme) -> Theme {
    match name {
        "dark" => Theme::Dark,
        "light" => Theme::Light,
        _ => auto,
    }
}

/// Decide the depth and theme purely over the environment, the
/// flags, and the terminal's background answer. Detection order: a
/// non-empty `NO_COLOR` means no colour; `--color` picks directly
/// (`auto` reads `COLORTERM`: `truecolor` or `24bit` is truecolor and
/// anything else, tmux over ssh included, is the 16 named colours;
/// the 256 palette only when asked for); at truecolor and 256 the
/// theme comes from `--theme`, then `COLORFGBG`, then the OSC 11
/// answer, falling back to dark. At 16 colours and under `NO_COLOR`
/// the theme changes no rendering, so no query ever runs there.
pub fn decide_color(
    env: &ColorEnv,
    color_flag: &str,
    theme_flag: &str,
    osc: OscAnswer,
) -> ColorChoice {
    if env.no_color.as_deref().is_some_and(|v| !v.is_empty()) {
        let theme = resolve_theme(
            theme_flag,
            theme_from_colorfgbg(env.colorfgbg.as_deref()).unwrap_or(Theme::Dark),
        );
        return ColorChoice {
            depth: ColorDepth::None,
            theme,
            query_background: false,
            reason: "NO_COLOR set".to_string(),
        };
    }
    let (depth, reason) = match color_flag {
        "16" => (ColorDepth::Ansi16, "--color 16".to_string()),
        "256" => (ColorDepth::Palette256, "--color 256".to_string()),
        "truecolor" => (ColorDepth::Truecolor, "--color truecolor".to_string()),
        _ => match env.colorterm.as_deref() {
            Some(term) if colorterm_is_truecolor(term) => {
                (ColorDepth::Truecolor, format!("COLORTERM={}", term.trim()))
            }
            Some(term) if !term.trim().is_empty() => {
                (ColorDepth::Ansi16, format!("COLORTERM={}", term.trim()))
            }
            _ => (ColorDepth::Ansi16, "COLORTERM unset".to_string()),
        },
    };
    // The theme only matters where hues render: truecolor and 256.
    // Elsewhere no query ever runs; COLORFGBG still applies cheaply.
    let matters = matches!(depth, ColorDepth::Truecolor | ColorDepth::Palette256);
    let (theme, query_background) = match theme_flag {
        "dark" => (Theme::Dark, false),
        "light" => (Theme::Light, false),
        _ => match theme_from_colorfgbg(env.colorfgbg.as_deref()) {
            Some(theme) => (theme, false),
            None if matters => (
                match osc {
                    OscAnswer::Light => Theme::Light,
                    OscAnswer::Dark | OscAnswer::Unknown => Theme::Dark,
                },
                matches!(osc, OscAnswer::Unknown),
            ),
            None => (Theme::Dark, false),
        },
    };
    ColorChoice {
        depth,
        theme,
        query_background,
        reason,
    }
}

/// The `?` help line naming what was detected: `colour: 16
/// (COLORTERM unset), theme dark`. The reason comes straight from
/// the decision, so the line can never disagree with it.
pub fn color_summary(choice: &ColorChoice) -> String {
    let depth = match choice.depth {
        ColorDepth::None => "none",
        ColorDepth::Ansi16 => "16",
        ColorDepth::Palette256 => "256",
        ColorDepth::Truecolor => "truecolor",
    };
    let theme = match choice.theme {
        Theme::Dark => "dark",
        Theme::Light => "light",
    };
    format!("colour: {} ({}), theme {}", depth, choice.reason, theme)
}

/// The OSC 11 background query budget: 100 ms by default, held open
/// longer when `KORAPY_TUI_QUERY_TIMEOUT_MS` names milliseconds,
/// clamped to 60 s so an exported huge value plus a silent terminal
/// cannot hang startup for longer. The startup keypress smoke test
/// holds the window open so its keypress lands mid-query on every
/// run, however loaded the host is; the stashed byte ends the read
/// at once, so startup never waits out the budget. Missing,
/// unparsable and zero values fall back to the default, so a typo
/// never hangs startup.
pub fn query_timeout() -> Duration {
    const DEFAULT_MS: u64 = 100;
    const MAX_MS: u64 = 60_000;
    let ms = std::env::var("KORAPY_TUI_QUERY_TIMEOUT_MS")
        .ok()
        .and_then(|raw| raw.trim().parse::<u64>().ok())
        .filter(|ms| *ms > 0)
        .map(|ms| ms.min(MAX_MS))
        .unwrap_or(DEFAULT_MS);
    Duration::from_millis(ms)
}

/// Whether the terminal answers the OSC 11 background query through
/// the injected IO: never touch input that is already waiting (a
/// keypress in flight skips the query instead of being eaten), then
/// send the query and parse the reply within the [`query_timeout`]
/// budget. Pure over the answers the
/// fakes give, so the keypress rule is tested, not trusted.
pub fn query_background_color(
    input_pending: &dyn Fn() -> bool,
    write_query: &dyn Fn(),
    read_reply: &dyn Fn(Duration) -> Option<String>,
) -> OscAnswer {
    if input_pending() {
        return OscAnswer::Unknown;
    }
    write_query();
    match read_reply(query_timeout()) {
        Some(reply) => parse_osc11_reply(&reply),
        None => OscAnswer::Unknown,
    }
}

/// Whether `byte` can extend `prefix` toward a genuine OSC 11
/// background reply: the exact `ESC ] 1 1 ;` header, then the colour
/// (`rgb:`-style lead letters, hex runs, `:` and `/`), closed by BEL
/// or `ESC \`. The reply reader stops at the first byte that cannot,
/// so a keypress typed mid-query that cannot continue the reply is
/// stashed for the event loop instead of corrupting the reply read
/// and being eaten by it. A `q` (or any letter outside the colour
/// lead) after the header is
/// such a byte; an `ESC` in content position only continues toward
/// the `ESC \` close, decided by the byte after it. Residual in-band
/// ambiguity, consciously kept: a keypress byte that does continue a
/// genuine in-flight prefix (a hex digit, `:`, `/`, or a colour-lead
/// letter typed exactly while reply bytes arrive) reads as reply
/// text and is eaten. Replaying a parse-failed fragment would
/// re-inject reply bytes as keys, which is worse; the `j` case and
/// every letter outside the colour lead stay stashed.
pub fn osc11_continues(prefix: &[u8], byte: u8) -> bool {
    const HEADER: &[u8] = b"\x1b]11;";
    if prefix.len() < HEADER.len() {
        let mut full = prefix.to_vec();
        full.push(byte);
        return HEADER.starts_with(&full);
    }
    if prefix.last() == Some(&0x1b) {
        return byte == b'\\';
    }
    matches!(
        byte,
        0x07 | 0x1b
            | b'0'..=b'9'
            | b'a'..=b'f'
            | b'A'..=b'F'
            | b':'
            | b'/'
            | b'r'
            | b'g'
            | b'i'
            | b'R'
            | b'G'
            | b'I'
    )
}

/// Parse an OSC 11 background reply (`ESC ] 11 ; rgb:RRRR/GGGG/BBBB`
/// closed by BEL or `ESC \`) into light or dark by relative
/// luminance. Anything else is `Unknown`: an unsupported terminal
/// falls back to dark, never to a guess.
pub fn parse_osc11_reply(reply: &str) -> OscAnswer {
    let lower = reply.to_lowercase();
    let Some(at) = lower.find("rgb:") else {
        return OscAnswer::Unknown;
    };
    let mut parts = lower[at + 4..].split('/');
    let channel = |part: Option<&str>| {
        let part = part?;
        let digits = part.get(
            ..part
                .find(|c: char| !c.is_ascii_hexdigit())
                .unwrap_or(part.len()),
        )?;
        if digits.is_empty() || digits.len() > 4 {
            return None;
        }
        let raw = u32::from_str_radix(digits, 16).ok()?;
        let max = (16u32.pow(digits.len() as u32) - 1).max(1);
        Some(raw as f64 / max as f64)
    };
    let (Some(r), Some(g), Some(b)) = (
        channel(parts.next()),
        channel(parts.next()),
        channel(parts.next()),
    ) else {
        return OscAnswer::Unknown;
    };
    let luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    if luminance > 0.5 {
        OscAnswer::Light
    } else {
        OscAnswer::Dark
    }
}

/// Whether the ASCII glyph set applies on top of `--ascii`: a
/// non-UTF-8 locale or `TERM=linux` falls back automatically, so a
/// terminal that cannot show the unicode set never gets it. The
/// locale read follows precedence (`LC_ALL`, then `LC_CTYPE`, then
/// `LANG`): the first set variable decides, and no variable set at
/// all assumes UTF-8.
pub fn auto_ascii() -> bool {
    if std::env::var("TERM").map(|t| t == "linux").unwrap_or(false) {
        return true;
    }
    for key in ["LC_ALL", "LC_CTYPE", "LANG"] {
        match std::env::var(key) {
            Ok(value) if !value.is_empty() => {
                let lower = value.to_lowercase();
                return !lower.contains("utf-8") && !lower.contains("utf8");
            }
            _ => {}
        }
    }
    false
}

/// The one ASCII decision every draw path shares: the `--ascii`
/// flag, the runtime `:ascii` switch, or the automatic fallback (a
/// non-UTF-8 locale or `TERM=linux`), resolved once at startup and
/// stored in `App`. Pure over the three stored facts, so no draw
/// path reads the environment itself. A second resolver for the
/// same fact is a bug, so `main`, the plain print and the live draw
/// all read this.
pub fn resolve_ascii(flag: bool, runtime: bool, auto: bool) -> bool {
    flag || runtime || auto
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Mutex, MutexGuard, OnceLock};

    fn env(no_color: Option<&str>, colorterm: Option<&str>, colorfgbg: Option<&str>) -> ColorEnv {
        ColorEnv {
            no_color: no_color.map(str::to_string),
            colorterm: colorterm.map(str::to_string),
            colorfgbg: colorfgbg.as_deref().map(str::to_string),
        }
    }

    #[test]
    fn flags_win_over_the_stored_answer() {
        assert_eq!(resolve_theme("dark", Theme::Dark), Theme::Dark);
        assert_eq!(resolve_theme("dark", Theme::Light), Theme::Dark);
        assert_eq!(resolve_theme("light", Theme::Dark), Theme::Light);
        assert_eq!(resolve_theme("light", Theme::Light), Theme::Light);
        assert_eq!(resolve_theme("auto", Theme::Dark), Theme::Dark);
        assert_eq!(resolve_theme("auto", Theme::Light), Theme::Light);
    }

    /// The one lock for every test that mutates process-global
    /// environment variables: Rust runs the tests in one binary on
    /// parallel threads, so two tests setting `LANG` at once read
    /// each other's values and fail spuriously. The guard holds
    /// this for its whole lifetime, serialising the env-mutating
    /// tests against each other.
    fn env_lock() -> &'static Mutex<()> {
        static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
        LOCK.get_or_init(|| Mutex::new(()))
    }

    /// Save the locale variables a test mutates and put them back
    /// after, holding the env lock so parallel tests never see each
    /// other's locale.
    struct LocaleGuard {
        saved: Vec<(String, Option<String>)>,
        _lock: MutexGuard<'static, ()>,
    }

    impl LocaleGuard {
        fn take() -> Self {
            let lock = env_lock().lock().unwrap();
            let mut saved = Vec::new();
            for key in [
                "TERM",
                "LC_ALL",
                "LC_CTYPE",
                "LANG",
                "COLORFGBG",
                "COLORTERM",
                "NO_COLOR",
                "KORAPY_TUI_QUERY_TIMEOUT_MS",
            ] {
                saved.push((key.to_string(), std::env::var(key).ok()));
            }
            LocaleGuard { saved, _lock: lock }
        }

        fn set(key: &str, value: Option<&str>) {
            match value {
                Some(value) => std::env::set_var(key, value),
                None => std::env::remove_var(key),
            }
        }
    }

    impl Drop for LocaleGuard {
        fn drop(&mut self) {
            for (key, value) in &self.saved {
                match value {
                    Some(value) => std::env::set_var(key, value),
                    None => std::env::remove_var(key),
                }
            }
        }
    }

    #[test]
    fn ascii_falls_back_without_a_utf8_locale_or_on_linux() {
        let _guard = LocaleGuard::take();
        LocaleGuard::set("TERM", Some("xterm-256color"));
        LocaleGuard::set("LC_ALL", None);
        LocaleGuard::set("LC_CTYPE", None);
        LocaleGuard::set("LANG", Some("en_US.UTF-8"));
        assert!(!auto_ascii(), "a UTF-8 locale keeps the unicode set");
        LocaleGuard::set("LANG", Some("C"));
        assert!(auto_ascii(), "a non-UTF-8 locale falls back to ASCII");
        LocaleGuard::set("LC_ALL", Some("en_US.UTF-8"));
        assert!(!auto_ascii(), "LC_ALL wins over a non-UTF-8 LANG");
        LocaleGuard::set("LC_ALL", None);
        LocaleGuard::set("LANG", None);
        assert!(!auto_ascii(), "no locale set assumes UTF-8");
        LocaleGuard::set("TERM", Some("linux"));
        assert!(auto_ascii(), "TERM=linux falls back to ASCII");
    }

    #[test]
    fn colorfgbg_names_light_over_bright_backgrounds() {
        assert_eq!(theme_from_colorfgbg(Some("0;15")), Some(Theme::Light));
        assert_eq!(theme_from_colorfgbg(Some("15;0")), Some(Theme::Dark));
        assert_eq!(
            theme_from_colorfgbg(Some("0;default;15")),
            Some(Theme::Light)
        );
        assert_eq!(theme_from_colorfgbg(Some("not-a-pair")), None);
        assert_eq!(theme_from_colorfgbg(None), None);
        assert_eq!(theme_from_colorfgbg(Some("")), None);
    }

    #[test]
    fn resolve_ascii_merges_flag_switch_and_fallback() {
        assert!(resolve_ascii(true, false, false), "the flag alone applies");
        assert!(
            resolve_ascii(false, true, false),
            "the runtime switch alone applies"
        );
        assert!(
            resolve_ascii(false, false, true),
            "the startup fallback applies without any flag"
        );
        assert!(
            !resolve_ascii(false, false, false),
            "no source keeps the unicode set"
        );
    }

    #[test]
    fn detection_runs_the_table_in_order() {
        // A non-empty NO_COLOR wins over everything, and no query
        // runs under it: there is no hue to pick a theme for.
        let choice = decide_color(
            &env(Some("1"), Some("truecolor"), Some("0;15")),
            "truecolor",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(choice.depth, ColorDepth::None);
        assert!(!choice.query_background);
        // An empty NO_COLOR must not disable colour, per convention.
        let choice = decide_color(
            &env(Some(""), Some("truecolor"), None),
            "auto",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(choice.depth, ColorDepth::Truecolor);
        // An explicit depth wins over COLORTERM, with its reason.
        let choice = decide_color(
            &env(None, Some("truecolor"), None),
            "256",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(choice.depth, ColorDepth::Palette256);
        assert_eq!(choice.reason, "--color 256");
        let choice = decide_color(
            &env(None, Some("truecolor"), None),
            "16",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(choice.depth, ColorDepth::Ansi16);
        // Under auto, truecolor/24bit is truecolor (any case) and
        // anything else, tmux over ssh included, is the 16 named
        // colours: the 256 palette only when asked for by the flag.
        for term in ["truecolor", "24bit", "TRUECOLOR", " truecolor "] {
            let choice = decide_color(
                &env(None, Some(term), None),
                "auto",
                "auto",
                OscAnswer::Unknown,
            );
            assert_eq!(choice.depth, ColorDepth::Truecolor, "COLORTERM={term:?}");
        }
        for term in ["xterm-256color", "", "dumb"] {
            let choice = decide_color(
                &env(None, Some(term), None),
                "auto",
                "auto",
                OscAnswer::Unknown,
            );
            assert_eq!(choice.depth, ColorDepth::Ansi16, "COLORTERM={term:?}");
        }
        let choice = decide_color(&env(None, None, None), "auto", "auto", OscAnswer::Unknown);
        assert_eq!(choice.depth, ColorDepth::Ansi16);
        assert_eq!(choice.reason, "COLORTERM unset");
        assert!(!choice.query_background, "no query at 16 colours");
    }

    #[test]
    fn theme_follows_flag_then_colorfgbg_then_query_then_dark() {
        // The flag wins outright, without any query.
        let choice = decide_color(
            &env(None, None, None),
            "truecolor",
            "light",
            OscAnswer::Light,
        );
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Light, false)
        );
        let choice = decide_color(
            &env(None, None, None),
            "truecolor",
            "dark",
            OscAnswer::Light,
        );
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Dark, false)
        );
        // COLORFGBG decides next, without any query.
        let choice = decide_color(
            &env(None, None, Some("0;15")),
            "truecolor",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Light, false)
        );
        let choice = decide_color(
            &env(None, None, Some("15;0")),
            "truecolor",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Dark, false)
        );
        // Unreadable COLORFGBG asks the terminal at truecolor and
        // 256, and the answer picks the theme.
        let choice = decide_color(
            &env(None, Some("truecolor"), Some("nope")),
            "auto",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(choice.depth, ColorDepth::Truecolor);
        assert!(choice.query_background, "the terminal is asked next");
        let answered = decide_color(
            &env(None, Some("truecolor"), Some("nope")),
            "auto",
            "auto",
            OscAnswer::Light,
        );
        assert_eq!(
            (answered.theme, answered.query_background),
            (Theme::Light, false)
        );
        let answered = decide_color(
            &env(None, Some("truecolor"), Some("nope")),
            "auto",
            "auto",
            OscAnswer::Dark,
        );
        assert_eq!(
            (answered.theme, answered.query_background),
            (Theme::Dark, false)
        );
        let choice = decide_color(&env(None, None, None), "256", "auto", OscAnswer::Unknown);
        assert!(choice.query_background, "256 asks too");
        // At 16 colours the theme changes no rendering: no query,
        // dark fallback.
        let choice = decide_color(&env(None, None, None), "16", "auto", OscAnswer::Light);
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Dark, false)
        );
        let choice = decide_color(&env(None, None, None), "16", "auto", OscAnswer::Unknown);
        assert_eq!(
            (choice.theme, choice.query_background),
            (Theme::Dark, false)
        );
    }

    #[test]
    fn the_help_line_names_what_was_detected() {
        let choice = decide_color(&env(None, None, None), "auto", "auto", OscAnswer::Unknown);
        assert_eq!(
            color_summary(&choice),
            "colour: 16 (COLORTERM unset), theme dark"
        );
        let choice = decide_color(
            &env(None, Some("truecolor"), None),
            "auto",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(
            color_summary(&choice),
            "colour: truecolor (COLORTERM=truecolor), theme dark"
        );
        let choice = decide_color(&env(None, None, None), "256", "light", OscAnswer::Unknown);
        assert_eq!(
            color_summary(&choice),
            "colour: 256 (--color 256), theme light"
        );
        let choice = decide_color(
            &env(Some("1"), None, None),
            "auto",
            "auto",
            OscAnswer::Unknown,
        );
        assert_eq!(
            color_summary(&choice),
            "colour: none (NO_COLOR set), theme dark"
        );
    }

    #[test]
    fn osc11_replies_parse_by_luminance() {
        assert_eq!(
            parse_osc11_reply("\x1b]11;rgb:ffff/ffff/ffff\x07"),
            OscAnswer::Light
        );
        assert_eq!(
            parse_osc11_reply("\x1b]11;rgb:0000/0000/0000\x1b\\"),
            OscAnswer::Dark
        );
        assert_eq!(
            parse_osc11_reply("\x1b]11;rgb:1111/1111/1111\x07"),
            OscAnswer::Dark
        );
        assert_eq!(parse_osc11_reply("rgb:fff/fff/fff"), OscAnswer::Light);
        assert_eq!(parse_osc11_reply("no reply here"), OscAnswer::Unknown);
        assert_eq!(
            parse_osc11_reply("\x1b]11;rgb:zzzz/zzzz/zzzz\x07"),
            OscAnswer::Unknown
        );
        assert_eq!(parse_osc11_reply(""), OscAnswer::Unknown);
    }

    #[test]
    fn only_reply_bytes_continue_an_osc11_read() {
        // The exact header builds byte by byte; anything else at
        // any header position is a keypress, not a reply.
        assert!(osc11_continues(b"", 0x1b));
        assert!(!osc11_continues(b"", b'q'));
        assert!(osc11_continues(b"\x1b", b']'));
        assert!(!osc11_continues(b"\x1b", b'['));
        assert!(osc11_continues(b"\x1b]1", b'1'));
        assert!(!osc11_continues(b"\x1b]1", b'q'));
        assert!(osc11_continues(b"\x1b]11", b';'));
        // Past the header the colour lead, hex, `:` and `/` read;
        // the review's `q` mid-query does not.
        let head = b"\x1b]11;";
        assert!(osc11_continues(head, b'r'));
        assert!(osc11_continues(b"\x1b]11;rgb", b':'));
        assert!(osc11_continues(b"\x1b]11;rgb:f", b'f'));
        assert!(osc11_continues(b"\x1b]11;rgb:ff", b'/'));
        assert!(!osc11_continues(b"\x1b]11;rgb:ff", b'q'));
        // BEL and the `ESC \` close read; an `ESC` in content
        // position only continues toward `\`, decided next byte.
        assert!(osc11_continues(b"\x1b]11;rgb:ff/ff/ff", 0x07));
        assert!(osc11_continues(b"\x1b]11;rgb:ff/ff/ff", 0x1b));
        assert!(osc11_continues(b"\x1b]11;rgb:ff/ff/ff\x1b", b'\\'));
        assert!(!osc11_continues(b"\x1b]11;rgb:ff/ff/ff\x1b", b'A'));
    }

    #[test]
    fn a_waiting_keypress_skips_the_query_instead_of_being_eaten() {
        use std::cell::Cell;
        // Input already pending: no write, no read, no answer.
        let wrote = Cell::new(false);
        let read = Cell::new(false);
        let answer = query_background_color(&|| true, &|| wrote.set(true), &|_| {
            read.set(true);
            None
        });
        assert_eq!(answer, OscAnswer::Unknown);
        assert!(!wrote.get(), "a keypress in flight skips the query write");
        assert!(!read.get(), "a keypress in flight skips the query read");
        // Idle input: the write goes out and the reply parses.
        let wrote = Cell::new(false);
        let answer = query_background_color(&|| false, &|| wrote.set(true), &|_| {
            Some("\x1b]11;rgb:ffff/ffff/ffff\x07".to_string())
        });
        assert!(wrote.get());
        assert_eq!(answer, OscAnswer::Light);
        // A silent terminal reads as no answer, never a guess.
        let answer = query_background_color(&|| false, &|| {}, &|_| None);
        assert_eq!(answer, OscAnswer::Unknown);
    }

    #[test]
    fn the_query_budget_defaults_to_100ms() {
        // The smoke test holds the window open through the
        // environment; anything missing, unparsable or zero falls
        // back to the 100 ms default instead of hanging startup.
        let _guard = LocaleGuard::take();
        LocaleGuard::set("KORAPY_TUI_QUERY_TIMEOUT_MS", None);
        assert_eq!(query_timeout(), Duration::from_millis(100));
        LocaleGuard::set("KORAPY_TUI_QUERY_TIMEOUT_MS", Some("not-a-number"));
        assert_eq!(query_timeout(), Duration::from_millis(100));
        LocaleGuard::set("KORAPY_TUI_QUERY_TIMEOUT_MS", Some("0"));
        assert_eq!(query_timeout(), Duration::from_millis(100));
        LocaleGuard::set("KORAPY_TUI_QUERY_TIMEOUT_MS", Some(" 30000 "));
        assert_eq!(query_timeout(), Duration::from_millis(30_000));
        LocaleGuard::set("KORAPY_TUI_QUERY_TIMEOUT_MS", Some("999999999"));
        assert_eq!(query_timeout(), Duration::from_millis(60_000));
    }

    #[test]
    fn status_words_map_to_the_sent_hues() {
        assert_eq!(tone_for_status("running"), Tone::Ok);
        assert_eq!(tone_for_status("quiet"), Tone::Warn);
        assert_eq!(tone_for_status("lost"), Tone::Err);
        assert_eq!(tone_for_status("failed"), Tone::Err);
        assert_eq!(tone_for_status("ended"), Tone::Idle);
        assert_eq!(tone_for_status("unknown"), Tone::Idle);
        assert_eq!(tone_for_status("not-a-status"), Tone::Idle);
    }

    #[test]
    fn hex_splits_into_channels_or_nothing() {
        assert_eq!(hex_to_rgb("#8ea6ff"), Some((0x8e, 0xa6, 0xff)));
        assert_eq!(hex_to_rgb("#000000"), Some((0, 0, 0)));
        assert_eq!(hex_to_rgb("8ea6ff"), None);
        assert_eq!(hex_to_rgb("#12345"), None);
        assert_eq!(hex_to_rgb("#zzzzzz"), None);
    }

    #[test]
    fn the_palette_resolves_per_theme_and_depth() {
        use ratatui::style::{Color, Modifier};
        // The same tone in the two themes is a different
        // foreground: `:theme light` really changes the screen.
        let dark = Palette::resolve(Theme::Dark, ColorDepth::Truecolor).style(Tone::Accent);
        let light = Palette::resolve(Theme::Light, ColorDepth::Truecolor).style(Tone::Accent);
        assert_ne!(dark, light);
        assert_eq!(dark.fg, Some(Color::Rgb(0x56, 0xc8, 0xe8)));
        assert_eq!(light.fg, Some(Color::Rgb(0x0b, 0x6e, 0x99)));
        // At 256 colours the same token lands on its fixed index.
        let at_256 = Palette::resolve(Theme::Dark, ColorDepth::Palette256).style(Tone::Accent);
        assert_eq!(at_256.fg, Some(Color::Indexed(80)));
        let at_256 = Palette::resolve(Theme::Light, ColorDepth::Palette256).style(Tone::Err);
        assert_eq!(at_256.fg, Some(Color::Indexed(160)));
        // At 16 colours the hues are the named ANSI colours, you
        // bold, the dim tiers and the unfocused border dim on the
        // terminal default, and text is never forced.
        let at_16 = Palette::resolve(Theme::Dark, ColorDepth::Ansi16);
        assert_eq!(at_16.style(Tone::Err).fg, Some(Color::Red));
        assert_eq!(at_16.style(Tone::You).fg, Some(Color::Magenta));
        assert!(at_16.style(Tone::You).add_modifier.contains(Modifier::BOLD));
        assert_eq!(at_16.style(Tone::Text).fg, None);
        assert_eq!(at_16.style(Tone::Idle).fg, None);
        assert!(at_16.style(Tone::Idle).add_modifier.contains(Modifier::DIM));
        // Under NO_COLOR no tone paints any foreground: glyphs,
        // words, bold and reverse carry the meaning alone, with the
        // carrier attributes per tone.
        for tone in ALL_TONES {
            let plain = Palette::resolve(Theme::Dark, ColorDepth::None).style(tone);
            assert_eq!(plain.fg, None, "{tone:?} paints under NO_COLOR");
        }
        assert!(Palette::resolve(Theme::Dark, ColorDepth::None)
            .style(Tone::You)
            .add_modifier
            .contains(Modifier::BOLD));
        assert!(Palette::resolve(Theme::Dark, ColorDepth::None)
            .style(Tone::Accent)
            .add_modifier
            .contains(Modifier::BOLD));
        assert!(Palette::resolve(Theme::Dark, ColorDepth::None)
            .style(Tone::Idle)
            .add_modifier
            .contains(Modifier::DIM));
        assert!(Palette::resolve(Theme::Dark, ColorDepth::None)
            .style(Tone::Dim)
            .add_modifier
            .contains(Modifier::DIM));
        assert!(Palette::resolve(Theme::Dark, ColorDepth::None)
            .style(Tone::Border)
            .add_modifier
            .contains(Modifier::DIM));
    }

    #[test]
    fn the_selection_bar_reverses_and_underlines_only_without_colour() {
        use ratatui::style::Modifier;
        // One rule for every selection bar: reverse everywhere,
        // underlined where no colour reaches.
        for depth in [
            ColorDepth::Ansi16,
            ColorDepth::Palette256,
            ColorDepth::Truecolor,
        ] {
            let bar = Palette::resolve(Theme::Dark, depth).selected(Tone::Text);
            assert!(
                bar.add_modifier.contains(Modifier::REVERSED),
                "{depth:?} reverses the bar"
            );
            assert!(
                !bar.add_modifier.contains(Modifier::UNDERLINED),
                "{depth:?} keeps colour bars underline-free"
            );
        }
        let bare = Palette::resolve(Theme::Dark, ColorDepth::None).selected(Tone::Text);
        assert!(
            bare.add_modifier.contains(Modifier::REVERSED),
            "NO_COLOR keeps the reverse"
        );
        assert!(
            bare.add_modifier.contains(Modifier::UNDERLINED),
            "NO_COLOR underlines the bar"
        );
        assert_eq!(
            bare.fg,
            Palette::resolve(Theme::Dark, ColorDepth::None)
                .style(Tone::Text)
                .fg,
            "the bar keeps its tone"
        );
    }

    #[test]
    fn the_hit_badge_reverses_and_underlines_only_without_colour() {
        use ratatui::style::Modifier;
        // One rule for every search-hit badge: warn reversed
        // everywhere, underlined where no colour reaches.
        for depth in [
            ColorDepth::Ansi16,
            ColorDepth::Palette256,
            ColorDepth::Truecolor,
        ] {
            let badge = Palette::resolve(Theme::Dark, depth).marked();
            assert!(
                badge.add_modifier.contains(Modifier::REVERSED),
                "{depth:?} reverses the badge"
            );
            assert!(
                !badge.add_modifier.contains(Modifier::UNDERLINED),
                "{depth:?} keeps colour badges underline-free"
            );
        }
        let bare = Palette::resolve(Theme::Dark, ColorDepth::None).marked();
        assert!(
            bare.add_modifier.contains(Modifier::REVERSED),
            "NO_COLOR keeps the reverse"
        );
        assert!(
            bare.add_modifier.contains(Modifier::UNDERLINED),
            "NO_COLOR underlines the badge"
        );
        assert_eq!(
            bare.fg,
            Palette::resolve(Theme::Dark, ColorDepth::None)
                .style(Tone::Warn)
                .fg,
            "the badge keeps its tone"
        );
    }

    #[test]
    fn sixteen_colours_never_touch_0_7_8_or_15() {
        use ratatui::style::Color;
        // Colour 8 is the background on some themes, so text drawn
        // in it vanishes; 0, 7 and 15 wash out or blind on the
        // opposite theme. The table only names hues and the default.
        let banned = [Color::Black, Color::Gray, Color::DarkGray, Color::White];
        for tone in ALL_TONES {
            let fg = Palette::resolve(Theme::Dark, ColorDepth::Ansi16)
                .style(tone)
                .fg;
            assert!(
                fg.is_none_or(|c| !banned.contains(&c)),
                "{tone:?} resolves to a banned ANSI colour",
            );
            let fg = Palette::resolve(Theme::Light, ColorDepth::Ansi16)
                .style(tone)
                .fg;
            assert!(
                fg.is_none_or(|c| !banned.contains(&c)),
                "{tone:?} resolves to a banned ANSI colour",
            );
        }
    }

    #[test]
    fn text_is_never_forced_at_any_depth() {
        for theme in [Theme::Dark, Theme::Light] {
            for depth in [
                ColorDepth::None,
                ColorDepth::Ansi16,
                ColorDepth::Palette256,
                ColorDepth::Truecolor,
            ] {
                let style = Palette::resolve(theme, depth).style(Tone::Text);
                assert_eq!(style.fg, None, "text paints no foreground at {depth:?}");
            }
        }
    }

    #[test]
    fn no_token_maps_to_white_or_a_beige_at_256() {
        // The old cube-only match turned text into 231 (pure white),
        // text-2 into 187 (beige) and err into 217 (pink): the fixed
        // indices below are the regression pin.
        let banned = [231u8, 187, 180, 181, 186, 188, 216, 217, 223, 224, 230];
        for tone in ALL_TONES {
            let def = tone_def(tone);
            for index in [def.dark_256, def.light_256].into_iter().flatten() {
                assert!(
                    !banned.contains(&index),
                    "{tone:?} maps to 256 index {index} (white or beige)"
                );
            }
        }
    }
}
