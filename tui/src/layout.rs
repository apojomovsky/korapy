//! Layout: breakpoints mapping size and peek state to areas.
//!
//! Breakpoints: under 40x12, under 60 columns, under 100 columns,
//! 100 columns and over. Under 40x12 the TUI shows only the
//! too-small line and still quits cleanly on `q` and `Ctrl-C`.
//! Needs you and Running now sit side by side from 100 columns up
//! and stack below that.

/// The size class for a terminal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Breakpoint {
    /// Under 40x12: the too-small line only.
    TooSmall,
    /// Under 60 columns: two-line rows, peek full screen on focus.
    Narrow,
    /// Under 100 columns: the stacked Home.
    Home,
    /// 100 columns and over: Needs you beside Running now.
    Wide,
}

/// Pick the breakpoint for a size.
pub fn breakpoint(width: u16, height: u16) -> Breakpoint {
    if width < 40 || height < 12 {
        Breakpoint::TooSmall
    } else if width < 60 {
        Breakpoint::Narrow
    } else if width < 100 {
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
