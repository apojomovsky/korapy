//! Layout: breakpoints mapping size and peek state to areas.
//!
//! Breakpoints: under 40x12, under 60 columns, under 100 columns,
//! 100 columns and over. Under 40x12 the TUI shows only the
//! too-small line and still quits cleanly on `q` and `Ctrl-C`.
//! The three Home panes stack full width (Running now, Needs you,
//! Limits) at every breakpoint; 100 columns and over only turns the
//! REF cap generous. The extra ledger columns and the peek pane
//! below them wait for the wide width (`crate::ledger::WIDE_WIDTH`).

/// The wide tier floor: one fact for every 100-column rule.
/// `breakpoint` tiers on it here and the ledger REF cap turns
/// generous on it there, so the two never drift apart.
pub const WIDE_TIER_MIN: usize = 100;

/// The size class for a terminal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Breakpoint {
    /// Under 40x12: the too-small line only.
    TooSmall,
    /// Under 60 columns: two-line rows, peek full screen on focus.
    Narrow,
    /// Under 100 columns: the stacked Home.
    Home,
    /// 100 columns and over: the stacked Home with the generous
    /// REF cap. The extra ledger columns and the peek pane still
    /// wait for the wide width.
    Wide,
}

/// Pick the breakpoint for a size.
pub fn breakpoint(width: u16, height: u16) -> Breakpoint {
    if width < 40 || height < 12 {
        Breakpoint::TooSmall
    } else if width < 60 {
        Breakpoint::Narrow
    } else if (width as usize) < WIDE_TIER_MIN {
        Breakpoint::Home
    } else {
        Breakpoint::Wide
    }
}

/// Which pane holds focus.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Pane {
    /// The Needs-you pane.
    #[default]
    NeedsYou,
    /// The Running-now pane.
    Agents,
    /// The Peek pane.
    Peek,
    /// The Limits pane.
    Limits,
}

/// The areas for one frame: header, body panes, peek, footer.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Areas {
    /// The size class this frame was laid out for.
    pub breakpoint: Breakpoint,
    /// Whether the peek pane takes the full screen.
    pub peek_fullscreen: bool,
}

impl Areas {
    /// Map a size and focus to areas.
    pub fn layout(width: u16, height: u16, focus: Pane) -> Self {
        let breakpoint = self::breakpoint(width, height);
        let peek_fullscreen = breakpoint == Breakpoint::Narrow && focus == Pane::Peek;
        Areas {
            breakpoint,
            peek_fullscreen,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn breakpoints_match_the_design() {
        assert_eq!(breakpoint(30, 10), Breakpoint::TooSmall);
        assert_eq!(breakpoint(50, 20), Breakpoint::Narrow);
        assert_eq!(breakpoint(80, 24), Breakpoint::Home);
        assert_eq!(breakpoint(100, 24), Breakpoint::Wide);
        assert_eq!(breakpoint(120, 40), Breakpoint::Wide);
        assert_eq!(
            breakpoint(WIDE_TIER_MIN as u16, 24),
            Breakpoint::Wide,
            "the tier floor is the Wide boundary, not a second copy of it"
        );
    }

    #[test]
    fn narrow_peek_goes_fullscreen_on_focus() {
        let areas = Areas::layout(50, 20, Pane::Peek);
        assert!(areas.peek_fullscreen);
        let areas = Areas::layout(50, 20, Pane::Agents);
        assert!(!areas.peek_fullscreen);
        let areas = Areas::layout(80, 24, Pane::Peek);
        assert!(!areas.peek_fullscreen);
    }
}
