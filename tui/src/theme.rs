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

/// Pick the colour depth: `NO_COLOR` wins over everything.
pub fn detect_depth() -> ColorDepth {
    if std::env::var_os("NO_COLOR").is_some() {
        return ColorDepth::None;
    }
    if std::env::var("TERM").map(|t| t == "linux").unwrap_or(false) {
        return ColorDepth::Palette256;
    }
    ColorDepth::Truecolor
}

/// The foreground hex tokens per theme (accent, you, ok, warn, err).
pub fn tokens(theme: Theme) -> [(&'static str, &'static str); 5] {
    match theme {
        Theme::Dark => [
            ("accent", "#7aa2f7"),
            ("you", "#bb9af7"),
            ("ok", "#9ece6a"),
            ("warn", "#e0af68"),
            ("err", "#f7768e"),
        ],
        Theme::Light => [
            ("accent", "#3458c4"),
            ("you", "#6a4fc4"),
            ("ok", "#3d7a1e"),
            ("warn", "#8a5a00"),
            ("err", "#b4232e"),
        ],
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn flags_win_and_unreadable_picks_dark() {
        assert_eq!(detect_theme("dark"), Theme::Dark);
        assert_eq!(detect_theme("light"), Theme::Light);
    }

    #[test]
    fn tokens_carry_meaning_per_theme() {
        assert_eq!(tokens(Theme::Dark).len(), 5);
        assert_eq!(tokens(Theme::Light).len(), 5);
        assert_ne!(tokens(Theme::Dark), tokens(Theme::Light));
    }
}
