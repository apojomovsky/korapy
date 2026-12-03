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
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ColorDepth {
    /// Full RGB.
    Truecolor,
    /// The 256 palette through one pure nearest-match function.
    Palette256,
    /// `NO_COLOR`: no colour at all.
    None,
}

/// Pick the theme: the flag wins, else `auto` reads `COLORFGBG`
/// (a light background picks light, anything unreadable is dark).
pub fn detect_theme(flag: &str) -> Theme {
    match flag {
        "dark" => Theme::Dark,
        "light" => Theme::Light,
        _ => {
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
/// non-UTF-8 locale or `TERM=linux`). A second resolver for the
/// same fact is a bug, so `main`, the plain print and the live draw
/// all read this.
pub fn effective_ascii(flag: bool, app_ascii: bool) -> bool {
    flag || app_ascii || auto_ascii()
}

/// Pick the colour depth: a non-empty `NO_COLOR` wins over
/// everything (an empty one must not disable colour, per the
/// convention).
pub fn detect_depth() -> ColorDepth {
    if std::env::var("NO_COLOR")
        .map(|v| !v.is_empty())
        .unwrap_or(false)
    {
        return ColorDepth::None;
    }
    if std::env::var("TERM").map(|t| t == "linux").unwrap_or(false) {
        return ColorDepth::Palette256;
    }
    ColorDepth::Truecolor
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
    fn effective_ascii_merges_flag_switch_and_fallback() {
        let _guard = LocaleGuard::take();
        assert!(effective_ascii(true, false), "the flag alone applies");
        assert!(
            effective_ascii(false, true),
            "the runtime switch alone applies"
        );
        LocaleGuard::set("TERM", Some("xterm-256color"));
        LocaleGuard::set("LC_ALL", None);
        LocaleGuard::set("LC_CTYPE", None);
        LocaleGuard::set("LANG", Some("en_US.UTF-8"));
        assert!(
            !effective_ascii(false, false),
            "a UTF-8 locale keeps the unicode set"
        );
        LocaleGuard::set("TERM", Some("linux"));
        assert!(
            effective_ascii(false, false),
            "TERM=linux falls back without any flag"
        );
    }

    #[test]
    fn an_empty_no_color_keeps_colour() {
        let _guard = LocaleGuard::take();
        LocaleGuard::set("NO_COLOR", Some(""));
        assert_ne!(detect_depth(), ColorDepth::None);
        LocaleGuard::set("NO_COLOR", Some("1"));
        assert_eq!(detect_depth(), ColorDepth::None);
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
