//! The one key table: every version 1 key mapped to an action.
//!
//! The hint bar and the help overlay are generated from this table,
//! so the two can never disagree. The bar lists only keys that work
//! now (the `:` line and `/` search belong to T5, so the table rows
//! stay mapped but out of the bar until then). Handlers live in
//! `app`: this module only names the mapping.

/// Where a keypress applies.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    /// The Home screen.
    Home,
    /// The full-screen agent view.
    Agent,
    /// The help overlay.
    Help,
    /// The `:` command line.
    Command,
    /// Incremental search.
    Search,
}

/// What a key does. Stub handlers in `app` own the behavior.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Action {
    /// Back out one level; quit on Home.
    BackOrQuit,
    /// Always quit at once.
    QuitNow,
    /// Move the selection by one row.
    MoveUp,
    /// Move the selection by one row.
    MoveDown,
    /// Move by a signed count (`5j` carries 5, `5k` carries -5).
    MoveCount(i32),
    /// First row.
    FirstRow,
    /// Last row.
    LastRow,
    /// Half a screen down.
    HalfDown,
    /// Half a screen up.
    HalfUp,
    /// Move pane focus.
    FocusNext,
    /// Move pane focus back.
    FocusPrev,
    /// Open: jump to the agent row, or open the agent view.
    Open,
    /// Close overlays and the agent view; never quits.
    Close,
    /// Pin or unpin peek to the selected row.
    PeekFollow,
    /// Fold or unfold the ended rows.
    FoldEnded,
    /// Jump to Needs you.
    JumpNeeds,
    /// Jump to Running now.
    JumpAgents,
    /// Jump to Peek.
    JumpPeek,
    /// Incremental search.
    Search,
    /// Next match.
    NextMatch,
    /// Previous match.
    PrevMatch,
    /// The `:` command line.
    CommandLine,
    /// Refetch the snapshot and the peek now.
    Refetch,
    /// The help overlay.
    Help,
}

/// One row of the key table.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct KeyBinding {
    /// The mode this binding applies in.
    pub mode: Mode,
    /// The key string as shown in help (`j`, `Ctrl-d`, `gg`, ...).
    pub key: &'static str,
    /// What it does.
    pub action: Action,
    /// The help text beside the key.
    pub help: &'static str,
}

/// The version 1 Home rows (section 3 of the design). Other modes
/// gain their rows with their handlers after T1; the table already
/// maps (mode, key), so no shape changes when they land.
pub const KEY_TABLE: &[KeyBinding] = &[
    KeyBinding {
        mode: Mode::Home,
        key: "q",
        help: "back / quit on Home",
        action: Action::BackOrQuit,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Ctrl-C",
        help: "quit at once",
        action: Action::QuitNow,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "j",
        help: "move down (counts work)",
        action: Action::MoveDown,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "k",
        help: "move up",
        action: Action::MoveUp,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Down",
        help: "move down",
        action: Action::MoveDown,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Up",
        help: "move up",
        action: Action::MoveUp,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "gg",
        help: "first row",
        action: Action::FirstRow,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "G",
        help: "last row",
        action: Action::LastRow,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Ctrl-d",
        help: "half screen down",
        action: Action::HalfDown,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Ctrl-u",
        help: "half screen up",
        action: Action::HalfUp,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "PgDn",
        help: "half screen down",
        action: Action::HalfDown,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "PgUp",
        help: "half screen up",
        action: Action::HalfUp,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Tab",
        help: "pane focus",
        action: Action::FocusNext,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Shift-Tab",
        help: "pane focus back",
        action: Action::FocusPrev,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "h",
        help: "pane focus",
        action: Action::FocusPrev,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "l",
        help: "pane focus",
        action: Action::FocusNext,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Enter",
        help: "open",
        action: Action::Open,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Esc",
        help: "close overlays",
        action: Action::Close,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "p",
        help: "peek follow",
        action: Action::PeekFollow,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "za",
        help: "fold ended",
        action: Action::FoldEnded,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "gn",
        help: "jump to Needs you",
        action: Action::JumpNeeds,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "ga",
        help: "jump to Running now",
        action: Action::JumpAgents,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "gp",
        help: "jump to Peek",
        action: Action::JumpPeek,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "/",
        help: "search",
        action: Action::Search,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "n",
        help: "next match",
        action: Action::NextMatch,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "N",
        help: "previous match",
        action: Action::PrevMatch,
    },
    KeyBinding {
        mode: Mode::Home,
        key: ":",
        help: "command",
        action: Action::CommandLine,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "r",
        help: "refetch",
        action: Action::Refetch,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "?",
        help: "this help",
        action: Action::Help,
    },
];

/// The help words for one Home key, straight from the table.
fn help_for(key: &str) -> &'static str {
    KEY_TABLE
        .iter()
        .find(|b| b.mode == Mode::Home && b.key == key)
        .map(|b| b.help)
        .unwrap_or("?")
}

/// Look up the action for a key in a mode.
pub fn lookup(mode: Mode, key: &str) -> Option<Action> {
    KEY_TABLE
        .iter()
        .find(|b| b.mode == mode && b.key == key)
        .map(|b| b.action)
}

/// Whether `key` starts a longer sequence in this mode (`g` starts
/// `gg`, `gn`, `ga` and `gp`). Home rows apply in every mode,
/// mirroring `lookup`'s fallback, so Agent sequences resolve the
/// same way once T2 adds its rows.
pub fn is_sequence_prefix(mode: Mode, key: &str) -> bool {
    KEY_TABLE
        .iter()
        .any(|b| (b.mode == mode || b.mode == Mode::Home) && b.key != key && b.key.starts_with(key))
}

/// The first key in the table carrying an action: the hint bar names
/// the table's own keys, never a hardcoded pair.
fn first_key_for(action: Action) -> &'static str {
    KEY_TABLE
        .iter()
        .find(|b| b.action == action)
        .map(|b| b.key)
        .unwrap_or("?")
}

/// The hint bar line for one focused pane, generated from the key
/// table: one `key words` pair per pinned row, so the bar and the
/// help overlay can never disagree. The move pair reads its keys
/// from the table's own move rows; the verbs are the shared words
/// (T5 renames the bar when its `:q :theme :ascii :help` line
/// lands). Every bar names Tab, Enter and `?`; panes where Enter
/// stays quiet (Peek, Limits) name their own working keys instead.
pub fn hint_bar(focus: crate::layout::Pane) -> String {
    use crate::layout::Pane;
    let back = format!(
        "{} {}",
        first_key_for(Action::BackOrQuit),
        crate::words::BACK_WORD
    );
    let panes = format!(
        "{} {}",
        first_key_for(Action::FocusNext),
        crate::words::PANES_WORD
    );
    let moves = format!(
        "{}/{} {}",
        first_key_for(Action::MoveDown),
        first_key_for(Action::MoveUp),
        crate::words::MOVE_WORD
    );
    let open = format!(
        "{} {}",
        first_key_for(Action::Open),
        match focus {
            Pane::Agents => crate::words::OPEN_WORD,
            _ => crate::words::JUMP_WORD,
        }
    );
    let fold = format!(
        "{} {}",
        first_key_for(Action::FoldEnded),
        crate::words::FOLD_WORD
    );
    let refetch = format!("{} {}", first_key_for(Action::Refetch), help_for("r"));
    let help = format!("{} {}", first_key_for(Action::Help), help_for("?"));
    match focus {
        Pane::Peek => {
            let follow = format!(
                "{} {}",
                first_key_for(Action::PeekFollow),
                crate::words::FOLLOW_WORD
            );
            format!("{back}  {panes}  {open}  {follow}  {refetch}  {help}")
        }
        Pane::Limits => format!("{back}  {panes}  {open}  {refetch}  {help}"),
        _ => format!("{back}  {panes}  {moves}  {open}  {fold}  {refetch}  {help}"),
    }
}

/// The help text, generated from the same key table.
pub fn help_text() -> String {
    let mut out = String::from("Help: every version 1 key (Esc closes, never quits)\n");
    for binding in KEY_TABLE {
        out.push_str(&format!(" {:<10} {}\n", binding.key, binding.help));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn every_version_1_key_is_mapped() {
        for key in [
            "q",
            "Ctrl-C",
            "j",
            "k",
            "Up",
            "Down",
            "gg",
            "G",
            "Ctrl-d",
            "Ctrl-u",
            "PgUp",
            "PgDn",
            "Tab",
            "Shift-Tab",
            "h",
            "l",
            "Enter",
            "Esc",
            "p",
            "za",
            "gn",
            "ga",
            "gp",
            "/",
            "n",
            "N",
            ":",
            "r",
            "?",
        ] {
            assert!(
                lookup(Mode::Home, key).is_some(),
                "version 1 key {key} has no mapping"
            );
        }
    }

    #[test]
    fn sequence_prefixes_park_and_full_keys_resolve() {
        assert!(is_sequence_prefix(Mode::Home, "g"));
        assert!(is_sequence_prefix(Mode::Home, "z"));
        assert!(!is_sequence_prefix(Mode::Home, "gg"));
        assert!(!is_sequence_prefix(Mode::Home, "j"));
        assert!(!is_sequence_prefix(Mode::Home, "x"));
        assert!(is_sequence_prefix(Mode::Agent, "g"));
    }

    #[test]
    fn the_hint_bar_names_the_table_move_keys() {
        use crate::layout::Pane;
        let bar = hint_bar(Pane::NeedsYou);
        assert!(
            bar.contains("j/k move"),
            "the move pair comes from the table, got {bar:?}"
        );
        assert!(
            !bar.contains(":q")
                && !bar.contains(":theme")
                && !bar.contains(":ascii")
                && !bar.contains(":help"),
            "the T5 command preview stays out of the bar, got {bar:?}"
        );
    }

    #[test]
    fn every_hint_bar_names_tab_enter_and_help() {
        use crate::layout::Pane;
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar(focus);
            for key in ["Tab", "Enter", "?"] {
                assert!(
                    bar.contains(key),
                    "{focus:?}: the bar names {key}, got {bar:?}"
                );
            }
        }
        assert!(
            hint_bar(Pane::NeedsYou).contains("Enter jump"),
            "needs-you jumps, got {:?}",
            hint_bar(Pane::NeedsYou)
        );
        assert!(
            hint_bar(Pane::Agents).contains("Enter open"),
            "agents opens, got {:?}",
            hint_bar(Pane::Agents)
        );
    }

    #[test]
    fn esc_never_quits_and_n_stays_next_match() {
        assert_eq!(lookup(Mode::Home, "Esc"), Some(Action::Close));
        assert_eq!(lookup(Mode::Home, "n"), Some(Action::NextMatch));
    }

    #[test]
    fn hint_and_help_come_from_the_same_table() {
        use crate::layout::Pane;
        let help = help_text();
        assert!(help.contains("j"));
        assert!(help.contains("refetch"));
        let bar = hint_bar(Pane::NeedsYou);
        assert!(bar.contains(help_for("r")));
        assert!(bar.contains(help_for("?")));
        let keys: HashSet<&str> = KEY_TABLE.iter().map(|b| b.key).collect();
        assert!(keys.contains("?"));
    }
}
