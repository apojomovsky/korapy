//! Theme: dark, light, auto; truecolor preferred, 256 fallback.
//!
//! The TUI never sets the terminal's own background: foreground
//! colours only. Tokens mirror the web (`tokens.css`): accent, you,
//! ok, warn, err, idle and the text tiers. `NO_COLOR` drops colour
//! entirely and the meaning stays carried by glyphs and words.

/// The two themes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Theme {
    /// Warm charcoal, the preferred dark set.
    #[default]
    Dark,
    /// The light set.
    Light,
}

/// Colour depth the terminal offers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ColorDepth {
    /// Full RGB.
    #[default]
    Truecolor,
    /// The 256 palette through one pure nearest-match function.
    Palette256,
    /// `NO_COLOR`: no colour at all.
    None,
}

/// The semantic tone of one drawn row: the status hues plus the
/// text tiers. The draw path maps each tone to a foreground style
/// through the resolved palette, so meaning stays carried by
/// glyphs, words, bold and reverse when the depth is `None`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tone {
    /// Ordinary body text (the `text` tier).
    Text,
    /// Secondary detail (the `text-2` tier).
    Dim,
    /// Running rows and the selection.
    Accent,
    /// Needs-you rows.
    You,
    /// The `ok` hue (limits chips, a later ticket's pane).
    Ok,
    /// Quiet rows.
    Warn,
    /// Lost and failed rows.
    Err,
    /// Ended rows and the folded line.
    Idle,
}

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
            depth: ColorDepth::Truecolor,
        }
    }
}

impl Palette {
    /// Resolve one palette from the stored pair.
    pub fn resolve(theme: Theme, depth: ColorDepth) -> Self {
        Palette { theme, depth }
    }

    /// The foreground style for one tone: the token hex as RGB at
    /// truecolor, through the pure nearest-match at 256 colours,
    /// and no foreground at all under `NO_COLOR`. Foreground only:
    /// the TUI never paints a background.
    pub fn style(&self, tone: Tone) -> ratatui::style::Style {
        match color_for(self.theme, self.depth, tone) {
            Some(color) => ratatui::style::Style::default().fg(color),
            None => ratatui::style::Style::default(),
        }
    }
}

/// The status word to its tone, mirroring the web's hues: running
/// is the accent, quiet warns, lost and failed err, ended and
/// unreadable rows idle. Unknown words idle too: no reading is
/// nothing to say, never a guess.
pub fn tone_for_status(status: &str) -> Tone {
    match status {
        "running" => Tone::Accent,
        "quiet" => Tone::Warn,
        "lost" | "failed" => Tone::Err,
        "ended" => Tone::Idle,
        _ => Tone::Idle,
    }
}

/// The token hex for one tone in one theme, straight from the
/// `tokens()` table.
fn token_hex(theme: Theme, tone: Tone) -> &'static str {
    let table = tokens(theme);
    let name = match tone {
        Tone::Text => "text",
        Tone::Dim => "text-2",
        Tone::Accent => "accent",
        Tone::You => "you",
        Tone::Ok => "ok",
        Tone::Warn => "warn",
        Tone::Err => "err",
        Tone::Idle => "idle",
    };
    table
        .iter()
        .find(|(key, _)| *key == name)
        .map(|(_, hex)| *hex)
        .unwrap_or("#ffffff")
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

/// The foreground colour for one tone, or `None` when the depth
/// carries no colour. Pure over the stored pair: no environment
/// read happens here.
pub fn color_for(theme: Theme, depth: ColorDepth, tone: Tone) -> Option<ratatui::style::Color> {
    use ratatui::style::Color;
    let hex = token_hex(theme, tone);
    match depth {
        ColorDepth::None => None,
        ColorDepth::Truecolor => {
            let (r, g, b) = hex_to_rgb(hex)?;
            Some(Color::Rgb(r, g, b))
        }
        ColorDepth::Palette256 => Some(Color::Indexed(nearest_256(hex).unwrap_or(7))),
    }
}

/// The stored `auto` answer: what `:theme auto` maps to, read
/// once at startup from `COLORFGBG` (a light background picks
/// light, anything unreadable is dark). `App` carries this fact so
/// the `:theme` switch never reads the environment itself.
pub fn detect_auto() -> Theme {
    let bg_light = std::env::var("COLORFGBG")
        .ok()
        .and_then(|v| v.rsplit(';').next().map(|s| s.to_string()))
        .and_then(|last| last.parse::<u32>().ok())
        .map(|bg| bg > 8)
        .unwrap_or(false);
    if bg_light {
        Theme::Light
    } else {
        Theme::Dark
    }
}

/// Map a theme name purely over the stored `auto` answer: `dark`
/// and `light` pick directly, `auto` (and anything else) takes
/// the stored value. No environment read happens here.
pub fn resolve_theme(name: &str, auto: Theme) -> Theme {
    match name {
        "dark" => Theme::Dark,
        "light" => Theme::Light,
        _ => auto,
    }
}

/// Pick the theme: the flag wins, else `auto` reads `COLORFGBG`
/// once (a light background picks light, anything unreadable is
/// dark). Startup only: the runtime `:theme` switch goes through
/// the pure `resolve_theme` over the stored `auto` answer.
pub fn detect_theme(flag: &str) -> Theme {
    match flag {
        "dark" => Theme::Dark,
        "light" => Theme::Light,
        _ => detect_auto(),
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

/// Pick the colour depth, read once at startup and stored in
/// `App`: a non-empty `NO_COLOR` wins over everything (an empty
/// one must not disable colour, per the convention), else a
/// `COLORTERM` of `truecolor` or `24bit` is truecolor and anything
/// else is the 256 palette through the pure nearest-match function
/// (a `TERM=xterm-256color` without `COLORTERM` is 256, not
/// truecolor).
pub fn detect_depth() -> ColorDepth {
    if std::env::var("NO_COLOR")
        .map(|v| !v.is_empty())
        .unwrap_or(false)
    {
        return ColorDepth::None;
    }
    let colorterm = std::env::var("COLORTERM")
        .unwrap_or_default()
        .to_lowercase();
    if colorterm == "truecolor" || colorterm == "24bit" {
        return ColorDepth::Truecolor;
    }
    ColorDepth::Palette256
}

/// The foreground hex tokens per theme, mirrored from the web's
/// `tokens.css`: the five status hues plus `idle` and the text tiers.
pub fn tokens(theme: Theme) -> [(&'static str, &'static str); 9] {
    match theme {
        Theme::Dark => [
            ("accent", "#8ea6ff"),
            ("you", "#bba2ff"),
            ("ok", "#5cc894"),
            ("warn", "#e6b45a"),
            ("err", "#ff8b80"),
            ("idle", "#918e86"),
            ("text", "#edebe6"),
            ("text-2", "#b8b5ad"),
            ("text-3", "#918e86"),
        ],
        Theme::Light => [
            ("accent", "#2f52cc"),
            ("you", "#6a3bc4"),
            ("ok", "#17754a"),
            ("warn", "#8c5900"),
            ("err", "#bd2f28"),
            ("idle", "#6e6a62"),
            ("text", "#1a1916"),
            ("text-2", "#4d4a43"),
            ("text-3", "#686459"),
        ],
    }
}

/// The pure nearest-match from a web hex token to the 256 palette:
/// each channel to one of six levels, then the 6x6x6 cube at 16.
/// Returns `None` for a malformed token instead of guessing.
pub fn nearest_256(hex: &str) -> Option<u8> {
    let hex = hex.strip_prefix('#')?;
    if hex.len() != 6 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let channel = |i: usize| u8::from_str_radix(&hex[i..i + 2], 16).ok();
    let level = |c: u8| (u16::from(c) * 5 + 127) / 255;
    let (r, g, b) = (level(channel(0)?), level(channel(2)?), level(channel(4)?));
    Some((16 + 36 * r + 6 * g + b) as u8)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Mutex, MutexGuard, OnceLock};

    #[test]
    fn flags_win_and_unreadable_picks_dark() {
        assert_eq!(detect_theme("dark"), Theme::Dark);
        assert_eq!(detect_theme("light"), Theme::Light);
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
    fn auto_theme_reads_colorfgbg_and_unreadable_picks_dark() {
        let _guard = LocaleGuard::take();
        assert_eq!(detect_theme("dark"), Theme::Dark);
        assert_eq!(detect_theme("light"), Theme::Light);
        LocaleGuard::set("COLORFGBG", Some("0;15"));
        assert_eq!(detect_theme("auto"), Theme::Light);
        LocaleGuard::set("COLORFGBG", Some("15;0"));
        assert_eq!(detect_theme("auto"), Theme::Dark);
        LocaleGuard::set("COLORFGBG", Some("not-a-pair"));
        assert_eq!(detect_theme("auto"), Theme::Dark);
        LocaleGuard::set("COLORFGBG", None);
        assert_eq!(detect_theme("auto"), Theme::Dark);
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
    fn an_empty_no_color_keeps_colour() {
        let _guard = LocaleGuard::take();
        LocaleGuard::set("NO_COLOR", Some(""));
        LocaleGuard::set("COLORTERM", Some("truecolor"));
        assert_eq!(detect_depth(), ColorDepth::Truecolor);
        LocaleGuard::set("NO_COLOR", Some("1"));
        assert_eq!(detect_depth(), ColorDepth::None);
    }

    #[test]
    fn colorterm_picks_truecolor_else_256() {
        let _guard = LocaleGuard::take();
        LocaleGuard::set("NO_COLOR", None);
        LocaleGuard::set("COLORTERM", Some("truecolor"));
        assert_eq!(detect_depth(), ColorDepth::Truecolor);
        LocaleGuard::set("COLORTERM", Some("24bit"));
        assert_eq!(detect_depth(), ColorDepth::Truecolor);
        LocaleGuard::set("COLORTERM", Some("TRUECOLOR"));
        assert_eq!(
            detect_depth(),
            ColorDepth::Truecolor,
            "the match ignores case"
        );
        LocaleGuard::set("COLORTERM", None);
        LocaleGuard::set("TERM", Some("xterm-256color"));
        assert_eq!(
            detect_depth(),
            ColorDepth::Palette256,
            "a 256-colour TERM without COLORTERM is 256, not truecolor"
        );
        LocaleGuard::set("COLORTERM", Some(""));
        assert_eq!(detect_depth(), ColorDepth::Palette256);
    }

    #[test]
    fn status_words_map_to_the_web_hues() {
        assert_eq!(tone_for_status("running"), Tone::Accent);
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
        use ratatui::style::Color;
        // The same tone in the two themes is a different
        // foreground: `:theme light` really changes the screen.
        let dark = Palette::resolve(Theme::Dark, ColorDepth::Truecolor).style(Tone::Accent);
        let light = Palette::resolve(Theme::Light, ColorDepth::Truecolor).style(Tone::Accent);
        assert_ne!(dark, light);
        assert_eq!(dark.fg, Some(Color::Rgb(0x8e, 0xa6, 0xff)));
        assert_eq!(light.fg, Some(Color::Rgb(0x2f, 0x52, 0xcc)));
        // At 256 colours the same token goes through the pure
        // nearest-match: the dark accent lands on its cube index.
        let at_256 = Palette::resolve(Theme::Dark, ColorDepth::Palette256).style(Tone::Accent);
        assert_eq!(
            at_256.fg,
            Some(Color::Indexed(nearest_256("#8ea6ff").unwrap()))
        );
        // Under NO_COLOR no tone paints any foreground: glyphs,
        // words, bold and reverse carry the meaning alone.
        for tone in [
            Tone::Text,
            Tone::Dim,
            Tone::Accent,
            Tone::You,
            Tone::Ok,
            Tone::Warn,
            Tone::Err,
            Tone::Idle,
        ] {
            let plain = Palette::resolve(Theme::Dark, ColorDepth::None).style(tone);
            assert_eq!(plain.fg, None, "{tone:?} paints under NO_COLOR");
        }
    }

    #[test]
    fn tokens_carry_meaning_per_theme() {
        assert_eq!(tokens(Theme::Dark).len(), 9);
        assert_eq!(tokens(Theme::Light).len(), 9);
        assert_ne!(tokens(Theme::Dark), tokens(Theme::Light));
    }

    #[test]
    fn nearest_match_hits_the_cube_corners() {
        assert_eq!(nearest_256("#000000"), Some(16));
        assert_eq!(nearest_256("#ffffff"), Some(231));
        assert_eq!(nearest_256("#ff0000"), Some(196));
        assert_eq!(nearest_256("nope"), None);
        assert_eq!(nearest_256("#12345"), None);
    }
}
