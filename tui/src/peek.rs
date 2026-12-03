//! The peek slot: T3 owns the peek text and follow pin.
//!
//! The stub handler below owns the peek action group so T3 never
//! edits `app`'s match arm: the follow pin already toggles, and the
//! jump row resolves through the key table.

use crate::app::Effect;
use crate::keys::Action;

/// The peek pane state: whether peek pins to the selected row.
#[derive(Debug, Default)]
pub struct PeekState {
    /// Whether peek follows the selection.
    pub following: bool,
}

/// Handle one peek-group action. T3 owns the peek fetch and text;
/// until then the pin toggles and the jump stays quiet.
pub fn on_action(state: &mut PeekState, action: Action) -> Vec<Effect> {
    match action {
        Action::PeekFollow => {
            state.following = !state.following;
            Vec::new()
        }
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn p_toggles_the_follow_pin() {
        let mut state = PeekState::default();
        assert!(!state.following);
        on_action(&mut state, Action::PeekFollow);
        assert!(state.following);
        on_action(&mut state, Action::PeekFollow);
        assert!(!state.following);
    }

    #[test]
    fn the_jump_row_resolves_and_stays_quiet() {
        let mut state = PeekState::default();
        assert_eq!(on_action(&mut state, Action::JumpPeek), Vec::new());
        assert!(!state.following);
    }
}
