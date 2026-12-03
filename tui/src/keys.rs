//! The one key table: every version 1 key mapped to an action.
//!
//! The hint bar and the help overlay are generated from this table,
//! so the two can never disagree. The bar lists the movement set;
//! the `/` search and `:` command line live in the help overlay and
//! on the prompt row while open. Handlers live in `app`: this
//! module only names the mapping.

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
        help: "help",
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
/// from the table's own move rows; the verbs are the shared words.
/// Every bar names `/` search and the `:` command line at 80
/// columns and up (the design lists the keys), plus Tab and `?`;
/// Needs you names Enter for the jump, Running now for the agent
/// view (T4 names its own Enter when Limits draws).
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
    // Enter jumps from Needs you and opens the agent view from
    // Running now (T4 names its own Enter when Limits draws), so
    // Peek names no Enter: it stays quiet there.
    let jump = format!(
        "{} {}",
        first_key_for(Action::Open),
        crate::words::JUMP_WORD
    );
    let open = format!(
        "{} {}",
        first_key_for(Action::Open),
        crate::words::OPEN_WORD
    );
    let fold = format!(
        "{} {}",
        first_key_for(Action::FoldEnded),
        crate::words::FOLD_WORD
    );
    let search = format!("{} {}", first_key_for(Action::Search), help_for("/"));
    let command = format!("{} {}", first_key_for(Action::CommandLine), help_for(":"));
    let refetch = format!("{} {}", first_key_for(Action::Refetch), help_for("r"));
    let help = format!("{} {}", first_key_for(Action::Help), help_for("?"));
    // Single spaces between pairs: the ten pairs must still fit at
    // 80 columns, where double spaces would cut the trailing keys.
    match focus {
        Pane::NeedsYou => {
            format!("{back} {panes} {moves} {jump} {fold} {search} {command} {refetch} {help}")
        }
        Pane::Agents => {
            format!("{back} {panes} {moves} {open} {fold} {search} {command} {refetch} {help}")
        }

        Pane::Peek => {
            // `p` closes the open pane now, and Esc returns focus
            // to the list: both ride the bar while Peek holds focus.
            let peek = format!(
                "{} {}",
                first_key_for(Action::PeekFollow),
                crate::words::PEEK_WORD
            );
            let back_to_list = format!(
                "{} {}",
                first_key_for(Action::Close),
                crate::words::BACK_TO_LIST_WORD
            );
            format!("{back} {panes} {peek} {back_to_list} {search} {command} {refetch} {help}")
        }
        Pane::Limits => {
            format!("{back} {panes} {search} {command} {refetch} {help}")
        }
    }
}

/// The compact hint bar for narrow terminals (under 80 columns):
/// the same table keys with no words, so `?` survives the cut. The
/// words drop before the keys: `/` and `:` stay listed.
pub fn hint_bar_compact(focus: crate::layout::Pane) -> String {
    use Action::*;
    let moves = format!("{}/{}", first_key_for(MoveDown), first_key_for(MoveUp));
    let mut keys = vec![
        first_key_for(BackOrQuit).to_string(),
        first_key_for(FocusNext).to_string(),
    ];
    match focus {
        crate::layout::Pane::NeedsYou => {
            keys.push(moves);
            keys.push(first_key_for(Open).to_string());
            keys.push(first_key_for(FoldEnded).to_string());
        }
        crate::layout::Pane::Agents => {
            keys.push(moves);
            keys.push(first_key_for(Open).to_string());
            keys.push(first_key_for(FoldEnded).to_string());
        }
        crate::layout::Pane::Peek => {
            keys.push(first_key_for(PeekFollow).to_string());
            keys.push(first_key_for(Close).to_string());
        }
        crate::layout::Pane::Limits => {}
    }
    keys.push(first_key_for(Search).to_string());
    keys.push(first_key_for(CommandLine).to_string());
    keys.push(first_key_for(Refetch).to_string());
    keys.push(first_key_for(Help).to_string());
    keys.join(" ")
}

/// The hint bar text for a size: the full `key words` pairs where
/// they fit (80 columns and over), the keys alone below that.
pub fn hint_text(focus: crate::layout::Pane, width: u16) -> String {
    if (width as usize) < 80 {
        hint_bar_compact(focus)
    } else {
        hint_bar(focus)
    }
}

/// The hint bar for the full-screen agent view: back out, close,
/// refetch and help, all from the key table like the Home bars.
pub fn hint_bar_agent() -> String {
    format!(
        "{} back  {} close  {} {}  {} {}",
        first_key_for(Action::BackOrQuit),
        first_key_for(Action::Close),
        first_key_for(Action::Refetch),
        help_for("r"),
        first_key_for(Action::Help),
        help_for("?"),
    )
}

/// The agent-view hint bar text for a size: the full pairs where
/// they fit, the keys alone below that.
pub fn hint_text_agent(width: u16) -> String {
    if (width as usize) < 80 {
        format!(
            "{} {} {} {}",
            first_key_for(Action::BackOrQuit),
            first_key_for(Action::Close),
            first_key_for(Action::Refetch),
            first_key_for(Action::Help),
        )
    } else {
        hint_bar_agent()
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
            bar.contains("/ search"),
            "the bar lists search at 80 columns and up, got {bar:?}"
        );
        assert!(
            bar.contains(": command"),
            "the bar lists the command line at 80 columns and up, got {bar:?}"
        );
        assert!(
            !bar.contains(":q")
                && !bar.contains(":theme")
                && !bar.contains(":ascii")
                && !bar.contains(":help"),
            "the T5 command preview stays out of the bar, got {bar:?}"
        );
        for focus in [Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar(focus);
            assert!(
                bar.contains("/ search") && bar.contains(": command"),
                "{focus:?}: every bar lists search and command, got {bar:?}"
            );
        }
    }

    #[test]
    fn every_hint_bar_names_tab_enter_and_help() {
        use crate::layout::Pane;
        // Needs you acts on Enter (the jump) and Running now acts
        // on it too (the agent view); Peek and Limits stay quiet
        // until their later tickets. Every bar names Tab and `?`.
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar(focus);
            for key in ["Tab", "?"] {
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
            "running now opens the agent view, got {:?}",
            hint_bar(Pane::Agents)
        );
        for focus in [Pane::Peek, Pane::Limits] {
            assert!(
                !hint_bar(focus).contains("Enter"),
                "{focus:?}: Enter stays quiet, got {:?}",
                hint_bar(focus)
            );
        }
        assert!(
            hint_bar(Pane::NeedsYou).contains("q quit"),
            "home quits on q, got {:?}",
            hint_bar(Pane::NeedsYou)
        );
    }

    #[test]
    fn the_agent_view_bar_names_back_close_refetch_and_help() {
        // The full-screen agent view backs out on `q` and closes on
        // Esc, refetches on `r` and names `?`: all from the table.
        let bar = hint_bar_agent();
        for key in ["q back", "Esc close", "r refetch", "? help"] {
            assert!(bar.contains(key), "the agent bar names {key}, got {bar:?}");
        }
        assert_eq!(hint_text_agent(80), bar);
        assert_eq!(hint_text_agent(79), "q Esc r ?");
        assert!(
            !hint_text_agent(79).contains("back"),
            "the compact agent bar drops words, got {:?}",
            hint_text_agent(79)
        );
    }

    #[test]
    fn compact_hint_drops_words_but_keeps_every_working_key() {
        use crate::layout::Pane;
        // Under 80 columns the bar is keys alone, so `?` survives
        // the cut; the working-key set matches the full bar.
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar_compact(focus);
            for key in ["q", "Tab", "r", "?"] {
                assert!(
                    bar.contains(key),
                    "{focus:?}: the compact bar names {key}, got {bar:?}"
                );
            }
            for word in ["quit", "panes", "move", "fold", "refetch"] {
                assert!(
                    !bar.contains(word),
                    "{focus:?}: the compact bar drops {word:?}, got {bar:?}"
                );
            }
        }
        assert!(hint_bar_compact(Pane::NeedsYou).contains("Enter"));
        assert!(hint_bar_compact(Pane::Agents).contains("Enter"));
        // Words drop before keys below 80 columns, but `/` and `:`
        // stay listed.
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar_compact(focus);
            assert!(
                bar.contains('/') && bar.contains(':'),
                "{focus:?}: the compact bar keeps / and :, got {bar:?}"
            );
        }
        assert_eq!(
            hint_text(Pane::NeedsYou, 79),
            hint_bar_compact(Pane::NeedsYou)
        );
        assert_eq!(hint_text(Pane::NeedsYou, 80), hint_bar(Pane::NeedsYou));
    }

    #[test]
    fn the_peek_bar_names_p_peek_and_esc() {
        // `p` closes the open pane now (not follow), and Esc returns
        // focus to the list: both ride the Peek bar.
        use crate::layout::Pane;
        let bar = hint_bar(Pane::Peek);
        assert!(
            bar.contains("p peek"),
            "the peek bar names the closer, got {bar:?}"
        );
        assert!(
            bar.contains("Esc back to list"),
            "the peek bar names the way back, got {bar:?}"
        );
        assert!(
            !bar.contains("close"),
            "Esc on Home only returns focus, never closes, got {bar:?}"
        );
        let compact = hint_bar_compact(Pane::Peek);
        assert!(compact.contains("p"), "compact keeps `p`, got {compact:?}");
        assert!(
            compact.contains("Esc"),
            "compact keeps Esc, got {compact:?}"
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
