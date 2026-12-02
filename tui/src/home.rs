//! The Home slot: T2 owns the rows, motions and search.
//!
//! The stub handlers below own the Home action group so T2 never
//! edits `app`'s match arm: focus moves and the ended-fold toggle
//! already work, and every motion row resolves through the key
//! table with its count.

use crate::app::Effect;
use crate::keys::Action;
use crate::layout::Pane;

/// The Home pane state: pane focus and the ended-rows fold.
#[derive(Debug, Default)]
pub struct HomeState {
    /// Whether ended rows fold into one line (`za`).
    pub fold_ended: bool,
    /// Which pane holds focus.
    pub focus: Pane,
}

fn focus_next(pane: Pane) -> Pane {
    match pane {
        Pane::NeedsYou => Pane::Agents,
        Pane::Agents => Pane::Peek,
        Pane::Peek => Pane::Limits,
        Pane::Limits => Pane::NeedsYou,
    }
}

fn focus_prev(pane: Pane) -> Pane {
    match pane {
        Pane::NeedsYou => Pane::Limits,
        Pane::Agents => Pane::NeedsYou,
        Pane::Peek => Pane::Agents,
        Pane::Limits => Pane::Peek,
    }
}

/// Handle one Home-group action. T2 owns the motions, jumps and
/// search rows; until then they resolve and stay quiet.
pub fn on_action(state: &mut HomeState, action: Action) -> Vec<Effect> {
    match action {
        Action::FoldEnded => {
            state.fold_ended = !state.fold_ended;
            Vec::new()
        }
        Action::FocusNext => {
            state.focus = focus_next(state.focus);
            Vec::new()
        }
        Action::FocusPrev => {
            state.focus = focus_prev(state.focus);
            Vec::new()
        }
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn za_folds_and_tab_cycles_focus() {
        let mut state = HomeState::default();
        assert!(!state.fold_ended);
        on_action(&mut state, Action::FoldEnded);
        assert!(state.fold_ended);
        on_action(&mut state, Action::FoldEnded);
        assert!(!state.fold_ended);
        assert_eq!(state.focus, Pane::NeedsYou);
        on_action(&mut state, Action::FocusNext);
        assert_eq!(state.focus, Pane::Agents);
        on_action(&mut state, Action::FocusPrev);
        assert_eq!(state.focus, Pane::NeedsYou);
    }

    #[test]
    fn motion_rows_resolve_and_stay_quiet() {
        let mut state = HomeState::default();
        for action in [
            Action::MoveUp,
            Action::MoveDown,
            Action::MoveCount,
            Action::FirstRow,
            Action::LastRow,
            Action::HalfDown,
            Action::HalfUp,
            Action::JumpNeeds,
            Action::JumpAgents,
            Action::Search,
            Action::NextMatch,
            Action::PrevMatch,
        ] {
            assert_eq!(on_action(&mut state, action), Vec::new());
        }
        assert!(!state.fold_ended);
        assert_eq!(state.focus, Pane::NeedsYou);
    }
}
