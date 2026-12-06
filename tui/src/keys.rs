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
    /// The Agents screen: the ruled table of every agent.
    Agents,
    /// The full-screen agent view.
    Agent,
    /// The one-screen needs-you detail view.
    Detail,
    /// The modal Enter popup (ticket 1553).
    Popup,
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
    /// Open the Enter popup straight on its Log tab (ticket 1568):
    /// the same target `Open` would open, with the Log tab active.
    OpenLog,
    /// Yank the selected ticket's URL through OSC 52, flashing it on
    /// the prompt row so it stays visible where the terminal refuses
    /// the sequence.
    Yank,
    /// Yank the selected ticket's reference (`repo#number`): the
    /// short word the table shows, for pasting into a chat.
    YankRef,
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
    /// Open the Agents screen from Home.
    OpenAgents,
    /// Cycle the Agents sort (`RUNNING`, `TICKET`, `PROJECT`, `ROLE`).
    CycleSort,
    /// Reverse the Agents sort (`S` inverts whichever key shows).
    ReverseSort,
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
    /// Pick a Decision option (`1`–`9` in the popup).
    PickOption,
    /// Open the discuss box on a Decision (`d` in the popup).
    Discuss,
    /// Open the own-answer box on a Decision (`o` in the popup).
    OwnAnswer,
    /// Open the note box on a picked option (`m` on the confirm
    /// line): the note rides with the pick as `--message`.
    Note,
    /// Move the open box text to its confirm line (`Ctrl-Enter` in
    /// the popup; `Enter` in the box does the same).
    BoxConfirm,
    /// Break the line in the open box (`Alt-Enter` in the popup).
    BoxNewline,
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
        key: "L",
        help: "open the Log tab",
        action: Action::OpenLog,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "y",
        help: "yank the ticket URL (tmux load-buffer, else OSC 52)",
        action: Action::Yank,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "Y",
        help: "yank the ticket reference (repo#number)",
        action: Action::YankRef,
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
    KeyBinding {
        mode: Mode::Popup,
        key: "Enter",
        help: "choose / confirm / send",
        action: Action::Open,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "d",
        help: "discuss it",
        action: Action::Discuss,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "o",
        help: "my own answer",
        action: Action::OwnAnswer,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "m",
        help: "note on the picked option",
        action: Action::Note,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Ctrl-Enter",
        help: "confirm the box text",
        action: Action::BoxConfirm,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Alt-Enter",
        help: "newline in the box",
        action: Action::BoxNewline,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "y",
        help: "yank the ticket URL (never sends)",
        action: Action::Yank,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Y",
        help: "yank the ticket reference (repo#number)",
        action: Action::YankRef,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "L",
        help: "log tab",
        action: Action::OpenLog,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Esc",
        help: "step back (help in place, closed)",
        action: Action::Close,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "q",
        help: "close the popup",
        action: Action::BackOrQuit,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "r",
        help: "refetch snapshot and peek",
        action: Action::Refetch,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "?",
        help: "help in place (Esc returns)",
        action: Action::Help,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Tab",
        help: "next tab (Summary Log Peek)",
        action: Action::FocusNext,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Shift-Tab",
        help: "previous tab",
        action: Action::FocusPrev,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "j",
        help: "move row / scroll down",
        action: Action::MoveDown,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "k",
        help: "move row / scroll up",
        action: Action::MoveUp,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Ctrl-d",
        help: "scroll down",
        action: Action::HalfDown,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "Ctrl-u",
        help: "scroll up",
        action: Action::HalfUp,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "g",
        help: "top",
        action: Action::FirstRow,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "G",
        help: "bottom",
        action: Action::LastRow,
    },
    KeyBinding {
        mode: Mode::Popup,
        key: "1-9",
        help: "pick option",
        action: Action::PickOption,
    },
    KeyBinding {
        mode: Mode::Home,
        key: "a",
        help: "agents table",
        action: Action::OpenAgents,
    },
    KeyBinding {
        mode: Mode::Agents,
        key: "s",
        help: "cycle sort",
        action: Action::CycleSort,
    },
    KeyBinding {
        mode: Mode::Agents,
        key: "S",
        help: "reverse sort",
        action: Action::ReverseSort,
    },
    KeyBinding {
        mode: Mode::Agents,
        key: "L",
        help: "open the Log tab",
        action: Action::OpenLog,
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
/// columns and up (the design lists the keys), plus Tab and `?`.
/// `enter_word` names what Enter does on the selected row
/// (`details`, `open` or `limits` from the words table): where Enter
/// stays quiet the pair is gone, so a silent key is never
/// advertised. Needs you drops the fold pair (it folds Running now
/// rows, advertised on the Running now bar) and the refetch pair
/// (refetch works from anywhere, advertised on every other bar and
/// in `?` help) so the per-row Enter verb and the yank pair still
/// fit at 80 columns.
/// One hint pair: the key and the word it names (empty for the
/// key-only compact bars). The bar builders below all share these,
/// so the tone spans the draw path paints measure the same text the
/// bar prints, never a parallel copy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HintPair {
    /// The key as the table names it.
    pub key: String,
    /// The word the key names, empty on the compact bars.
    pub label: String,
}

impl HintPair {
    /// One `key words` pair.
    pub fn pair(key: &str, label: &str) -> Self {
        HintPair {
            key: key.to_string(),
            label: label.to_string(),
        }
    }

    /// One key alone, for the compact bars.
    pub fn key_only(key: &str) -> Self {
        HintPair {
            key: key.to_string(),
            label: String::new(),
        }
    }
}

/// Render hint pairs with a separator, measuring the tone spans the
/// draw path paints: keys read accent bold, labels text-2. Key-only
/// pairs read accent bold with no label span.
fn render_pairs(pairs: &[HintPair], sep: &str) -> (String, Vec<crate::table::ToneSpan>) {
    use crate::table::ToneSpan;
    use crate::theme::Tone;
    let mut line = String::new();
    let mut spans = Vec::new();
    let mut col = 0usize;
    for (i, pair) in pairs.iter().enumerate() {
        if i > 0 {
            line.push_str(sep);
            col += crate::table::display_width(sep);
        }
        let start = col;
        line.push_str(&pair.key);
        col += crate::table::display_width(&pair.key);
        spans.extend(ToneSpan::of(start, col, Tone::Accent).map(|span| span.bold()));
        if !pair.label.is_empty() {
            line.push(' ');
            col += 1;
            let start = col;
            line.push_str(&pair.label);
            col += crate::table::display_width(&pair.label);
            spans.extend(ToneSpan::of(start, col, Tone::Dim));
        }
    }
    (line, spans)
}

/// The hint pairs for one focused Home pane: one `key words` pair per
/// pinned row, so the bar and the help overlay can never disagree.
pub fn hint_pairs(focus: crate::layout::Pane, enter_word: Option<&str>) -> Vec<HintPair> {
    use crate::layout::Pane;
    let back = HintPair::pair(first_key_for(Action::BackOrQuit), crate::words::BACK_WORD);
    let panes = HintPair::pair(first_key_for(Action::FocusNext), crate::words::PANES_WORD);
    let moves = HintPair::pair(
        &format!(
            "{}/{}",
            first_key_for(Action::MoveDown),
            first_key_for(Action::MoveUp)
        ),
        crate::words::MOVE_WORD,
    );
    // Enter says what it does on the selected row: the caller maps
    // the row's target to the words verb, and a quiet row passes
    // `None` so no Enter pair shows.
    let enter = enter_word.map(|word| HintPair::pair(first_key_for(Action::Open), word));
    let fold = HintPair::pair(first_key_for(Action::FoldEnded), crate::words::FOLD_WORD);
    let search = HintPair::pair(first_key_for(Action::Search), help_for("/"));
    let command = HintPair::pair(first_key_for(Action::CommandLine), help_for(":"));
    let refetch = HintPair::pair(first_key_for(Action::Refetch), help_for("r"));
    let yank = HintPair::pair(first_key_for(Action::Yank), crate::words::YANK_WORD);
    let help = HintPair::pair(first_key_for(Action::Help), help_for("?"));
    match focus {
        Pane::NeedsYou => {
            let mut parts = vec![back, panes, moves];
            parts.extend(enter);
            parts.extend([yank, search, command, help]);
            parts
        }
        Pane::Agents => {
            let mut parts = vec![back, panes, moves];
            parts.extend(enter);
            parts.extend([fold, search, command, refetch, help]);
            parts
        }
        Pane::Peek => {
            // `p` closes the open pane now, and Esc returns focus
            // to the list: both ride the bar while Peek holds focus.
            let peek = HintPair::pair(first_key_for(Action::PeekFollow), crate::words::PEEK_WORD);
            let back_to_list = HintPair::pair(
                first_key_for(Action::Close),
                crate::words::BACK_TO_LIST_WORD,
            );
            vec![
                back,
                panes,
                peek,
                back_to_list,
                search,
                command,
                refetch,
                help,
            ]
        }
        Pane::Limits => vec![back, panes, search, command, refetch, help],
    }
}

pub fn hint_bar(focus: crate::layout::Pane, enter_word: Option<&str>) -> String {
    // Single spaces between pairs: the pairs must still fit at 80
    // columns, where double spaces would cut the trailing keys.
    render_pairs(&hint_pairs(focus, enter_word), " ").0
}

/// The hint bar line with the tone spans the draw path paints: keys
/// accent bold, labels text-2.
pub fn hint_bar_spans(
    focus: crate::layout::Pane,
    enter_word: Option<&str>,
) -> (String, Vec<crate::table::ToneSpan>) {
    render_pairs(&hint_pairs(focus, enter_word), " ")
}

/// The compact hint bar for narrow terminals (under 80 columns):
/// the same table keys with no words, so `?` survives the cut. The
/// words drop before the keys: `/` and `:` stay listed. A quiet Enter
/// stays out like its words do. Needs you keeps the fold key (it
/// still folds from there): only the words pair moves to Running
/// now, where the fold acts.
/// The compact hint keys for narrow terminals (under 80 columns):
/// the same table keys with no words, so `?` survives the cut.
pub fn hint_keys_compact(focus: crate::layout::Pane, enter: bool) -> Vec<HintPair> {
    use Action::*;
    let moves = format!("{}/{}", first_key_for(MoveDown), first_key_for(MoveUp));
    // The Agents key rides every compact bar: `a` opens the table
    // from anywhere on Home.
    let mut keys = vec![
        HintPair::key_only(first_key_for(BackOrQuit)),
        HintPair::key_only(first_key_for(FocusNext)),
        HintPair::key_only(first_key_for(OpenAgents)),
    ];
    match focus {
        crate::layout::Pane::NeedsYou => {
            keys.push(HintPair::key_only(&moves));
            if enter {
                keys.push(HintPair::key_only(first_key_for(Open)));
            }
            keys.push(HintPair::key_only(first_key_for(Yank)));
            keys.push(HintPair::key_only(first_key_for(FoldEnded)));
        }
        crate::layout::Pane::Agents => {
            keys.push(HintPair::key_only(&moves));
            if enter {
                keys.push(HintPair::key_only(first_key_for(Open)));
            }
            keys.push(HintPair::key_only(first_key_for(FoldEnded)));
        }
        crate::layout::Pane::Peek => {
            keys.push(HintPair::key_only(first_key_for(PeekFollow)));
            keys.push(HintPair::key_only(first_key_for(Close)));
        }
        crate::layout::Pane::Limits => {}
    }
    keys.push(HintPair::key_only(first_key_for(Search)));
    keys.push(HintPair::key_only(first_key_for(CommandLine)));
    keys.push(HintPair::key_only(first_key_for(Refetch)));
    keys.push(HintPair::key_only(first_key_for(Help)));
    keys
}

pub fn hint_bar_compact(focus: crate::layout::Pane, enter: bool) -> String {
    render_pairs(&hint_keys_compact(focus, enter), " ").0
}

/// The hint bar text for a size: the full `key words` pairs where
/// they fit (100 columns and over, with the `a agents` pair), the
/// full bar plus the bare `a` key at 80-99 columns, the keys alone
/// below that. `enter_word` names what Enter does on the selected
/// row, or is `None` where Enter stays quiet; the compact bar keeps
/// the key for the same rows.
pub fn hint_text(focus: crate::layout::Pane, width: u16, enter_word: Option<&str>) -> String {
    hint_text_spans(focus, width, enter_word).0
}

/// The hint bar text with the tone spans the draw path paints: keys
/// accent bold, labels text-2.
pub fn hint_text_spans(
    focus: crate::layout::Pane,
    width: u16,
    enter_word: Option<&str>,
) -> (String, Vec<crate::table::ToneSpan>) {
    if (width as usize) < 80 {
        render_pairs(&hint_keys_compact(focus, enter_word.is_some()), " ")
    } else if (width as usize) >= 100 {
        let mut pairs = hint_pairs(focus, enter_word);
        insert_agents_pair(&mut pairs);
        render_pairs(&pairs, " ")
    } else {
        let mut pairs = hint_pairs(focus, enter_word);
        insert_agents_key(&mut pairs);
        let rendered = render_pairs(&pairs, " ");
        if crate::table::display_width(&rendered.0) > 80 {
            pairs.retain(|pair| pair.key != first_key_for(Action::Refetch));
            render_pairs(&pairs, " ")
        } else {
            rendered
        }
    }
}

/// The index after the panes pair, where the Agents key rides on
/// the wide Home bars. Falls back to the end when the panes pair
/// is absent, so the key is never lost.
fn after_panes(pairs: &[HintPair]) -> usize {
    let panes = HintPair::pair(first_key_for(Action::FocusNext), crate::words::PANES_WORD);
    pairs
        .iter()
        .position(|pair| *pair == panes)
        .map_or(pairs.len(), |at| at + 1)
}

/// The Home hint bar names the Agents pair where the bar has room
/// (100 columns and up, where the ledger tables sit side by side),
/// so the floor-size bar never cuts `? help`. The pair reads from
/// the same key table as every other pair.
fn insert_agents_pair(pairs: &mut Vec<HintPair>) {
    let pair = HintPair::pair(first_key_for(Action::OpenAgents), crate::words::AGENTS_WORD);
    let at = after_panes(pairs);
    pairs.insert(at, pair);
}

/// The Home hint bar at 80-99 columns: the full bar plus the bare
/// `a` key after the panes pair, so the Agents screen stays
/// discoverable where `a agents` does not fit. Drop order when the
/// bar would exceed 80 columns: `r refetch` first (it refetches from
/// anywhere and stays named on the wider bars and in `?` help);
/// search, the command line, Tab and `?` ride every bar and are never
/// dropped. The key reads from the same key table as every pair.
fn insert_agents_key(pairs: &mut Vec<HintPair>) {
    let key = HintPair::key_only(first_key_for(Action::OpenAgents));
    let at = after_panes(pairs);
    pairs.insert(at, key);
}

/// The hint bar for the Agents screen: home, move, open, sort, fold,
/// peek, yank, search, command and help, all from the key table like
/// the Home bars. `Enter` names `open` only while a row is selected
/// and peek rides as its bare key, so the bar stays under 80
/// columns.
pub fn hint_bar_agents(enter: bool) -> String {
    let back = format!(
        "{} {}",
        first_key_for(Action::BackOrQuit),
        crate::words::HOME_WORD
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
        crate::words::OPEN_WORD
    );
    let sort = format!(
        "{}/{} {}",
        first_key_for(Action::CycleSort),
        first_key_for(Action::ReverseSort),
        crate::words::SORT_WORD
    );
    let fold = format!(
        "{} {}",
        first_key_for(Action::FoldEnded),
        crate::words::FOLD_WORD
    );
    let search = format!("{} {}", first_key_for(Action::Search), help_for("/"));
    let command = format!("{} {}", first_key_for(Action::CommandLine), help_for(":"));
    let yank = format!(
        "{} {}",
        first_key_for(Action::Yank),
        crate::words::YANK_WORD
    );
    let help = format!("{} {}", first_key_for(Action::Help), help_for("?"));
    // The bare peek key: `p peek` with its word does not fit the 80
    // columns this bar guarantees (like the bare `a` key on the Home
    // bars), so the key rides alone and `?` help names what it does.
    let peek = first_key_for(Action::PeekFollow).to_string();
    let mut parts = vec![back, moves];
    if enter {
        parts.push(open);
    }
    parts.push(sort);
    parts.push(fold);
    parts.push(peek);
    parts.push(yank);
    parts.push(search);
    parts.push(command);
    parts.push(help);
    parts.join(" ")
}

/// The Agents hint bar text for a size: the full pairs where they
/// fit, the keys alone below that.
pub fn hint_text_agents(width: u16, enter: bool) -> String {
    if (width as usize) < 80 {
        let mut keys = vec![
            first_key_for(Action::BackOrQuit).to_string(),
            format!(
                "{}/{}",
                first_key_for(Action::MoveDown),
                first_key_for(Action::MoveUp)
            ),
        ];
        if enter {
            keys.push(first_key_for(Action::Open).to_string());
        }
        keys.push(first_key_for(Action::CycleSort).to_string());
        keys.push(first_key_for(Action::ReverseSort).to_string());
        keys.push(first_key_for(Action::FoldEnded).to_string());
        keys.push(first_key_for(Action::PeekFollow).to_string());
        keys.push(first_key_for(Action::Yank).to_string());
        keys.push(first_key_for(Action::Search).to_string());
        keys.push(first_key_for(Action::CommandLine).to_string());
        keys.push(first_key_for(Action::Refetch).to_string());
        keys.push(first_key_for(Action::Help).to_string());
        keys.join(" ")
    } else {
        hint_bar_agents(enter)
    }
}

/// The agent-view hint pairs: back out, close, refetch and help,
/// all from the key table like the Home bars.
pub fn hint_pairs_agent() -> Vec<HintPair> {
    vec![
        HintPair::pair(first_key_for(Action::BackOrQuit), "back"),
        HintPair::pair(first_key_for(Action::Close), "close"),
        HintPair::pair(first_key_for(Action::Refetch), help_for("r")),
        HintPair::pair(first_key_for(Action::Help), help_for("?")),
    ]
}

/// The agent-view key-only pairs for narrow terminals.
pub fn hint_keys_agent() -> Vec<HintPair> {
    vec![
        HintPair::key_only(first_key_for(Action::BackOrQuit)),
        HintPair::key_only(first_key_for(Action::Close)),
        HintPair::key_only(first_key_for(Action::Refetch)),
        HintPair::key_only(first_key_for(Action::Help)),
    ]
}

/// The hint bar for the full-screen agent view.
pub fn hint_bar_agent() -> String {
    render_pairs(&hint_pairs_agent(), "  ").0
}

/// The agent-view hint bar text for a size: the full pairs where
/// they fit, the keys alone below that.
pub fn hint_text_agent(width: u16) -> String {
    hint_text_agent_spans(width).0
}

/// The agent-view hint bar with the tone spans the draw path
/// paints: keys accent bold, labels text-2.
pub fn hint_text_agent_spans(width: u16) -> (String, Vec<crate::table::ToneSpan>) {
    if (width as usize) < 80 {
        render_pairs(&hint_keys_agent(), " ")
    } else {
        render_pairs(&hint_pairs_agent(), "  ")
    }
}

/// The detail-view hint pairs: back out, close, yank the shown URL,
/// refetch and help, all from the key table like the Home bars.
pub fn hint_pairs_detail() -> Vec<HintPair> {
    vec![
        HintPair::pair(first_key_for(Action::BackOrQuit), "back"),
        HintPair::pair(first_key_for(Action::Close), "close"),
        HintPair::pair(first_key_for(Action::Yank), crate::words::YANK_WORD),
        HintPair::pair(first_key_for(Action::Refetch), help_for("r")),
        HintPair::pair(first_key_for(Action::Help), help_for("?")),
    ]
}

/// The detail-view key-only pairs for narrow terminals.
pub fn hint_keys_detail() -> Vec<HintPair> {
    vec![
        HintPair::key_only(first_key_for(Action::BackOrQuit)),
        HintPair::key_only(first_key_for(Action::Close)),
        HintPair::key_only(first_key_for(Action::Yank)),
        HintPair::key_only(first_key_for(Action::Refetch)),
        HintPair::key_only(first_key_for(Action::Help)),
    ]
}

/// The hint bar for the needs-you detail view.
pub fn hint_bar_detail() -> String {
    render_pairs(&hint_pairs_detail(), "  ").0
}

/// The detail-view hint bar text for a size: the full pairs where
/// they fit, the keys alone below that.
pub fn hint_text_detail(width: u16) -> String {
    hint_text_detail_spans(width).0
}

/// The detail-view hint bar with the tone spans the draw path
/// paints: keys accent bold, labels text-2.
pub fn hint_text_detail_spans(width: u16) -> (String, Vec<crate::table::ToneSpan>) {
    if (width as usize) < 80 {
        render_pairs(&hint_keys_detail(), " ")
    } else {
        render_pairs(&hint_pairs_detail(), "  ")
    }
}

/// The help text, generated from the same key table. The copy
/// lines come first, so the 80x24 overlay never cuts them.
pub fn help_text() -> String {
    // How copying works, in the overlay itself: inside tmux `y`
    // pipes the URL into `tmux load-buffer -w -` (needs tmux 3.2
    // or newer with `set-clipboard` set so tmux owns the
    // clipboard); a terminal write is only ever sent, never a
    // verified copy, and a silent tmux reports `tmux did not
    // answer`. The toast says which step won.
    let mut out =
        String::from("Copy: `y` pipes the URL into `tmux load-buffer -w -` inside tmux\n");
    out.push_str(" (tmux 3.2 or newer, `set-clipboard` set), else an OSC 52 send\n");
    out.push_str(" (sent, unverified; `tmux did not answer` when wedged).\n");
    out.push_str("A toast bottom-right names which step won.\n");
    out.push_str("Help: every version 1 key (Esc steps back, never quits)\n");
    for binding in KEY_TABLE {
        out.push_str(&format!(" {:<10} {}\n", binding.key, binding.help));
    }
    out.push_str("Saved copies: the TUI starts from the last good snapshot,\n");
    out.push_str("labelled with its age (`saved copy, 4m`); `r` refetches at\n");
    out.push_str("once, and `--no-saved-copy` (or `KORAPY_TUI_NO_SAVED_COPY=1`)\n");
    out.push_str("disables every saved-copy read and write.\n");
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
            "y",
            "Y",
            "L",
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
            "a",
        ] {
            assert!(
                lookup(Mode::Home, key).is_some(),
                "version 1 key {key} has no mapping"
            );
        }
        assert_eq!(
            lookup(Mode::Agents, "s"),
            Some(Action::CycleSort),
            "the agents sort cycles on s"
        );
        assert_eq!(
            lookup(Mode::Agents, "S"),
            Some(Action::ReverseSort),
            "the agents sort reverses on S"
        );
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
        use crate::words;
        let bar = hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD));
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
            let bar = hint_bar(focus, Some(words::OPEN_WORD));
            assert!(
                bar.contains("/ search") && bar.contains(": command"),
                "{focus:?}: every bar lists search and command, got {bar:?}"
            );
        }
    }

    #[test]
    fn every_hint_bar_names_tab_enter_and_help() {
        use crate::layout::Pane;
        use crate::words;
        // Needs you and Running now say what Enter does on the
        // selected row (details, open or limits); Peek and Limits
        // stay quiet until their later tickets. Every bar names Tab
        // and `?`.
        for (focus, enter) in [
            (Pane::NeedsYou, Some(words::DETAILS_WORD)),
            (Pane::Agents, Some(words::OPEN_WORD)),
            (Pane::Peek, None),
            (Pane::Limits, None),
        ] {
            let bar = hint_bar(focus, enter);
            for key in ["Tab", "?"] {
                assert!(
                    bar.contains(key),
                    "{focus:?}: the bar names {key}, got {bar:?}"
                );
            }
        }
        assert!(
            hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD)).contains("Enter details"),
            "a row with no agent row opens the detail view, got {:?}",
            hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD))
        );
        assert!(
            hint_bar(Pane::NeedsYou, Some(words::OPEN_WORD)).contains("Enter open"),
            "a row with an agent row jumps first, got {:?}",
            hint_bar(Pane::NeedsYou, Some(words::OPEN_WORD))
        );
        assert!(
            hint_bar(Pane::NeedsYou, Some(words::LIMITS_WORD)).contains("Enter limits"),
            "a limit row parks on Limits, got {:?}",
            hint_bar(Pane::NeedsYou, Some(words::LIMITS_WORD))
        );
        assert!(
            hint_bar(Pane::Agents, Some(words::OPEN_WORD)).contains("Enter open"),
            "running now opens the agent view, got {:?}",
            hint_bar(Pane::Agents, Some(words::OPEN_WORD))
        );
        for focus in [Pane::Peek, Pane::Limits] {
            assert!(
                !hint_bar(focus, None).contains("Enter"),
                "{focus:?}: Enter stays quiet, got {:?}",
                hint_bar(focus, None)
            );
        }
        assert!(
            !hint_bar(Pane::NeedsYou, None).contains("Enter"),
            "a quiet Enter row advertises no Enter, got {:?}",
            hint_bar(Pane::NeedsYou, None)
        );
        for enter in [
            Some(words::DETAILS_WORD),
            Some(words::OPEN_WORD),
            Some(words::LIMITS_WORD),
            None,
        ] {
            let bar = hint_bar(Pane::NeedsYou, enter);
            assert!(
                bar.contains("y yank"),
                "the needs-you bar names the yank pair, got {bar:?}"
            );
            assert!(
                !bar.contains("refetch"),
                "the needs-you bar drops refetch for room, got {bar:?}"
            );
        }
        // The per-row verb still fits the 80-column bar: every
        // Needs you wording rides the bottom row uncut.
        for enter in [
            Some(words::DETAILS_WORD),
            Some(words::OPEN_WORD),
            Some(words::LIMITS_WORD),
            None,
        ] {
            let bar = hint_bar(Pane::NeedsYou, enter);
            assert!(
                bar.len() <= 80,
                "the needs-you bar fits 80 columns with {enter:?}, got {bar:?}"
            );
        }
        assert!(
            hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD)).contains("q quit"),
            "home quits on q, got {:?}",
            hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD))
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
        use crate::words;
        // Under 80 columns the bar is keys alone, so `?` survives
        // the cut; every working key stays listed (the full
        // Needs-you bar drops the refetch pair for room, the
        // compact bar keeps it).
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar_compact(focus, true);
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
        assert!(hint_bar_compact(Pane::NeedsYou, true).contains("Enter"));
        assert!(hint_bar_compact(Pane::Agents, true).contains("Enter"));
        assert!(!hint_bar_compact(Pane::NeedsYou, false).contains("Enter"));
        assert!(
            hint_bar_compact(Pane::NeedsYou, true).contains('y'),
            "the compact needs-you bar keeps the yank key, got {:?}",
            hint_bar_compact(Pane::NeedsYou, true)
        );
        // Words drop before keys below 80 columns, but `/` and `:`
        // stay listed.
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            let bar = hint_bar_compact(focus, true);
            assert!(
                bar.contains('/') && bar.contains(':'),
                "{focus:?}: the compact bar keeps / and :, got {bar:?}"
            );
        }
        assert_eq!(
            hint_text(Pane::NeedsYou, 79, Some(words::DETAILS_WORD)),
            hint_bar_compact(Pane::NeedsYou, true)
        );
        // At exactly 80 columns the bar is the full bar plus the bare
        // `a` key, never the `a agents` pair, and it stays uncut: the
        // refetch pair drops first when the key would overflow it.
        let bar = hint_text(Pane::NeedsYou, 80, Some(words::DETAILS_WORD));
        assert!(
            bar.split_whitespace().any(|token| token == "a"),
            "the 80-wide bar keeps the bare a key, got {bar:?}"
        );
        assert!(
            !bar.contains("a agents"),
            "the 80-wide bar keeps the pair out, got {bar:?}"
        );
        assert!(bar.len() <= 80, "the 80-wide bar stays uncut, got {bar:?}");
    }

    #[test]
    fn the_home_bar_names_the_agents_key_at_every_width() {
        use crate::layout::Pane;
        use crate::words;
        for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
            for enter in [None, Some(words::OPEN_WORD)] {
                assert!(
                    hint_text(focus, 60, enter)
                        .split_whitespace()
                        .any(|token| token == "a"),
                    "{focus:?}: the compact bar keeps the a key"
                );
                for width in [80u16, 99] {
                    let bar = hint_text(focus, width, enter);
                    assert!(
                        bar.split_whitespace().any(|token| token == "a"),
                        "{focus:?} at {width}: the bare a key rides the bar, got {bar:?}"
                    );
                    assert!(
                        !bar.contains("a agents"),
                        "{focus:?} at {width}: the pair stays out for room, got {bar:?}"
                    );
                    assert!(
                        bar.len() <= 80,
                        "{focus:?} at {width}: the bar stays uncut, got {bar:?}"
                    );
                }
                for width in [100u16, 120] {
                    assert!(
                        hint_text(focus, width, enter).contains("a agents"),
                        "{focus:?} at {width}: the wide home bar names a, got {:?}",
                        hint_text(focus, width, enter)
                    );
                }
            }
        }
    }

    #[test]
    fn the_agents_bar_fits_eighty_columns_and_names_its_keys() {
        let bar = hint_bar_agents(true);
        for pair in [
            "q home",
            "j/k move",
            "Enter open",
            "s/S sort",
            "za fold",
            "y yank",
            "/ search",
            ": command",
            "? help",
        ] {
            assert!(
                bar.contains(pair),
                "the agents bar names {pair}, got {bar:?}"
            );
        }
        assert!(bar.len() <= 80, "the agents bar fits 80, got {bar:?}");
        assert_eq!(hint_text_agents(80, true), bar);
        assert!(!hint_bar_agents(false).contains("Enter"));
        assert!(
            bar.split(' ').any(|key| key == "p"),
            "the agents bar lists the peek key, got {bar:?}"
        );
        assert!(hint_text_agents(79, true).contains('s'));
        assert!(
            hint_text_agents(79, true).split(' ').any(|key| key == "p"),
            "the compact agents bar keeps `p`, got {:?}",
            hint_text_agents(79, true)
        );
    }

    #[test]
    fn the_peek_bar_names_p_peek_and_esc() {
        // `p` closes the open pane now (not follow), and Esc returns
        // focus to the list: both ride the Peek bar.
        use crate::layout::Pane;
        use crate::words;
        let bar = hint_bar(Pane::Peek, Some(words::OPEN_WORD));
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
        let compact = hint_bar_compact(Pane::Peek, true);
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
    fn yank_copies_the_ticket_url() {
        // `y` rides the one key table like every other key, so the
        // help overlay documents it with no extra wiring.
        assert_eq!(lookup(Mode::Home, "y"), Some(Action::Yank));
        let help = help_text();
        assert!(
            help.contains("yank the ticket URL"),
            "the help overlay documents the yank key, got {help:?}"
        );
    }

    #[test]
    fn yank_ref_copies_the_ticket_reference() {
        // `Y` rides the one key table too, on Home with every other
        // mode falling back to the Home row like `y` already does.
        assert_eq!(lookup(Mode::Home, "Y"), Some(Action::YankRef));
        for mode in [Mode::Agents, Mode::Agent, Mode::Detail] {
            assert_eq!(
                lookup(mode, "Y").or_else(|| lookup(Mode::Home, "Y")),
                Some(Action::YankRef),
                "{mode:?} falls back to the Home Y row"
            );
        }
        let help = help_text();
        assert!(
            help.contains("yank the ticket reference"),
            "the help overlay documents the reference key, got {help:?}"
        );
    }

    #[test]
    fn the_detail_bar_names_back_close_yank_refetch_and_help() {
        // The detail view backs out on `q`, closes on Esc, yanks on
        // `y` and refetches on `r`: all from the key table like the
        // Home bars.
        let bar = hint_bar_detail();
        for pair in ["q back", "Esc close", "y yank", "r refetch", "? help"] {
            assert!(
                bar.contains(pair),
                "the detail bar names {pair}, got {bar:?}"
            );
        }
        assert!(
            bar.len() <= 80,
            "the detail bar fits 80 columns, got {bar:?}"
        );
        assert_eq!(hint_text_detail(80), bar);
        assert_eq!(hint_text_detail(79), "q Esc y r ?");
        assert!(
            !hint_text_detail(79).contains("yank"),
            "the compact detail bar drops words, got {:?}",
            hint_text_detail(79)
        );
    }

    #[test]
    fn hint_and_help_come_from_the_same_table() {
        use crate::layout::Pane;
        use crate::words;
        let help = help_text();
        assert!(help.contains("j"));
        assert!(help.contains("refetch"));
        let bar = hint_bar(Pane::NeedsYou, Some(words::DETAILS_WORD));
        assert!(bar.contains(words::YANK_WORD));
        assert!(bar.contains(help_for("?")));
        let agents = hint_bar(Pane::Agents, Some(words::OPEN_WORD));
        assert!(agents.contains(help_for("r")));
        let keys: HashSet<&str> = KEY_TABLE.iter().map(|b| b.key).collect();
        assert!(keys.contains("?"));
    }
}
