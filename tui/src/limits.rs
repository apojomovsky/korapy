//! The limits slot: a later ticket owns the limits pane.
//!
//! No version 1 key addresses the limits pane, so the stub handler
//! below answers nothing yet. The slot exists so that ticket routes
//! its keys here instead of editing `app`'s match arm.

use crate::app::Effect;
use crate::keys::Action;

/// The limits pane state. A later ticket grows this with the pane.
#[derive(Debug, Default)]
pub struct LimitsState {}

/// Handle one limits-group action: none exists in version 1.
pub fn on_action(_state: &mut LimitsState, _action: Action) -> Vec<Effect> {
    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn no_version_1_key_addresses_limits() {
        let mut state = LimitsState {};
        assert_eq!(on_action(&mut state, Action::Refetch), Vec::new());
    }
}
