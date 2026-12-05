//! T5 search and the `:` command line: pure match and parse helpers.
//!
//! Search highlights and jumps but never hides rows: matching returns
//! hits in screen order (needs-you items first, then agent rows in
//! snapshot order) and `n` / `N` move the cursor and the selection
//! onto them. The `:` line parses one command per submit; the app
//! layer executes it. Nothing here touches IO or the clock.

use crate::home;
use crate::model::Snapshot;

/// One search hit in screen order: a needs-you item by its index in
/// the sent order, or an agent row by its id.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Hit {
    /// A needs-you item index into the sent item order.
    Need(usize),
    /// An agent row id.
    Agent(String),
}

/// Where the cursor and the selection sat before `/` search
/// opened: `Esc` restores them, as vim does.
#[derive(Debug, Default, Clone)]
pub struct SavedCursor {
    /// The needs-you cursor index.
    pub need_cursor: usize,
    /// The selected agent id.
    pub selected: Option<String>,
    /// Which pane held focus.
    pub focus: crate::layout::Pane,
}

/// The search box: the query, whether keystrokes still edit it, and
/// the index into the current matches the cursor sits on.
#[derive(Debug, Default, Clone)]
pub struct SearchState {
    /// The current query text.
    pub query: String,
    /// While true, keystrokes edit the query instead of acting.
    pub editing: bool,
    /// The index into the current matches.
    pub current: usize,
    /// The cursor and selection saved when `/` opened.
    pub saved: SavedCursor,
}

/// The `:` command line: its buffer and whether keystrokes edit it.
#[derive(Debug, Default, Clone)]
pub struct CommandState {
    /// The text after the `:`.
    pub buffer: String,
    /// While true, keystrokes edit the buffer instead of acting.
    pub editing: bool,
    /// The one-line feedback after a go-to with no match: shown on
    /// the prompt row until the next key.
    pub notice: Option<String>,
}

/// The one parsed `:` command per submit.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    /// `:q`: quit at once.
    Quit,
    /// `:theme dark|light|auto`: pick the theme.
    Theme(String),
    /// `:ascii`: switch to the ASCII glyph set.
    Ascii,
    /// `:agents`: open the Agents screen.
    Agents,
    /// `:help`: open the help overlay.
    Help,
    /// A go-to query (`:42`, `:repo-a#41`): jump to that ticket.
    GoTo(String),
    /// Anything else: stay quiet.
    Unknown(String),
}

/// Lowercased haystack for one needs-you item, built from the
/// cleaned, displayed text: the displayed kind word (never the raw
/// key), the ref, title, why and do the pane shows.
fn need_haystack(item: &crate::model::NeedsYouItem) -> String {
    let kind = item.kind.as_deref().unwrap_or("");
    [
        crate::render::clean(crate::words::kind_title(kind)),
        crate::render::clean(item.ref_.as_deref().unwrap_or("")),
        crate::render::clean(item.title.as_deref().unwrap_or("")),
        crate::render::clean(item.why.as_deref().unwrap_or("")),
        crate::render::clean(item.do_.as_deref().unwrap_or("")),
    ]
    .join(" ")
    .to_lowercase()
}

/// Lowercased haystack for one agent row, built from the cleaned,
/// displayed text: the server-sent status word the cell prints, the
/// ticket ref, the project, the role, the starter word and the
/// title. The id is not displayed and not searched; the run time
/// changes every second and is not searched either.
fn agent_haystack(row: &crate::model::AgentRow) -> String {
    [
        crate::render::clean(crate::home::row_status(row)),
        crate::render::clean(&crate::home::ticket_ref(row)),
        crate::render::clean(row.project.as_deref().unwrap_or("")),
        crate::render::clean(row.role.as_deref().unwrap_or("")),
        crate::agents_view::resolve_started_by(row.started_by.as_deref(), row.id.as_deref()),
        crate::render::clean(row.title.as_deref().unwrap_or("")),
    ]
    .join(" ")
    .to_lowercase()
}

/// Every hit for `query` in screen order: needs-you items first (in
/// the sent order), then agent rows in snapshot order. An empty
/// query matches nothing; matching never hides or re-sorts rows.
pub fn matches_for(snapshot: Option<&Snapshot>, query: &str, fold_ended: bool) -> Vec<Hit> {
    let needle = query.to_lowercase();
    if needle.is_empty() {
        return Vec::new();
    }
    let Some(doc) = snapshot else {
        return Vec::new();
    };
    let mut hits = Vec::new();
    for (index, item) in home::needs_items(doc).iter().enumerate() {
        if need_haystack(item).contains(&needle) {
            hits.push(Hit::Need(index));
        }
    }
    if let Some(crate::model::Section::Data(rows)) = doc.agents.as_ref() {
        for row in rows {
            if fold_ended && home::row_status(row) == "ended" {
                continue;
            }
            let Some(id) = row.id.clone() else {
                continue;
            };
            if id.is_empty() {
                continue;
            }
            if agent_haystack(row).contains(&needle) {
                hits.push(Hit::Agent(id));
            }
        }
    }
    hits
}

/// The char-index ranges of every case-insensitive occurrence of
/// `query` in `line`, non-overlapping and in order. The draw path
/// styles these spans bold and reversed (never colour alone), so a
/// match reads without colour too. An empty query matches nothing.
///
/// The ranges index the original `line` chars, never a lowercased
/// copy: some mappings change the length (`İ` lowercases to two
/// chars), so lowercased indexes would slice the wrong span or run
/// past the end and panic the draw path. Matching compares each
/// original char's lowercase expansion in turn, which accepts
/// exactly the same matches as comparing the concatenated
/// expansions, while every span stays a valid slice of `line`.
pub fn match_spans(line: &str, query: &str) -> Vec<(usize, usize)> {
    if query.is_empty() {
        return Vec::new();
    }
    let needle: Vec<char> = query.to_lowercase().chars().collect();
    if needle.is_empty() {
        return Vec::new();
    }
    let orig: Vec<char> = line.chars().collect();
    let mut spans = Vec::new();
    let mut at = 0;
    while at < orig.len() {
        match match_end_at(&orig, at, &needle) {
            Some(end) => {
                spans.push((at, end));
                at = end;
            }
            None => at += 1,
        }
    }
    spans
}

/// The end index of a match starting at `start`, or `None`: every
/// char of the needle must equal the concatenated per-char
/// lowercase expansions of `orig[start..end]`, so the returned end
/// is always an original-char boundary within bounds.
fn match_end_at(orig: &[char], start: usize, needle: &[char]) -> Option<usize> {
    let mut want = 0;
    let mut at = start;
    while want < needle.len() && at < orig.len() {
        for piece in orig[at].to_lowercase() {
            if want < needle.len() && piece == needle[want] {
                want += 1;
            } else {
                return None;
            }
        }
        at += 1;
    }
    if want == needle.len() {
        Some(at)
    } else {
        None
    }
}

/// Step one match forward, wrapping around the list.
pub fn next_index(len: usize, current: usize) -> usize {
    if len == 0 {
        0
    } else {
        (current + 1) % len
    }
}

/// Step one match back, wrapping around the list.
pub fn prev_index(len: usize, current: usize) -> usize {
    if len == 0 {
        0
    } else {
        (current + len - 1) % len
    }
}

/// How many go-to candidate rows the `:` line shows above the
/// prompt while editing.
pub const GOTO_CANDIDATES_MAX: usize = 5;

/// Parse one submitted `:` line. A leading `:` is tolerated so the
/// parser and the editing buffer agree on the shape. Any other
/// non-empty text is a go-to query: the app layer lists the fuzzy
/// candidates while editing and jumps to the first on Enter, so an
/// unknown command text is never silent.
pub fn parse_command(input: &str) -> Command {
    let text = input.strip_prefix(':').unwrap_or(input).trim();
    if text == "q" || text == "quit" {
        return Command::Quit;
    }
    if text == "ascii" {
        return Command::Ascii;
    }
    if text == "agents" {
        return Command::Agents;
    }
    if text == "help" {
        return Command::Help;
    }
    // The theme switch takes only a word-boundary `theme` plus a
    // valid name: `:theme-9` or `:themes` names a visible row and
    // stays a go-to query, and anything else starting with `theme`
    // (an unknown name like `:theme neon`, or the bare `:theme`
    // with no name) falls through to the go-to path so the
    // no-match line answers instead of silence.
    if let Some(rest) = text.strip_prefix("theme") {
        if rest.starts_with(char::is_whitespace) {
            let name = rest.trim();
            if !name.contains(char::is_whitespace) && ["dark", "light", "auto"].contains(&name) {
                return Command::Theme(name.to_string());
            }
        }
    }
    if text.is_empty() {
        return Command::Unknown(text.to_string());
    }
    Command::GoTo(text.to_string())
}

/// Every go-to candidate for a query in jump order: the exact
/// matches first, then the fuzzy substring matches, each in
/// snapshot order. Each entry is the agent id and its ticket ref.
/// The `:` line shows the first `GOTO_CANDIDATES_MAX` above the
/// prompt while editing; Enter takes the first and moves the
/// selection (and focus) there.
pub fn goto_candidates(
    snapshot: Option<&Snapshot>,
    query: &str,
    fold_ended: bool,
) -> Vec<(String, String)> {
    let Some(doc) = snapshot else {
        return Vec::new();
    };
    let query = query.trim();
    if query.is_empty() {
        return Vec::new();
    }
    let mut out = goto_exact_all(doc, query, fold_ended);
    let exact: Vec<String> = out.iter().map(|(id, _)| id.clone()).collect();
    for (id, reference) in goto_fuzzy_all(doc, query, fold_ended) {
        if !exact.iter().any(|seen| seen == &id) {
            out.push((id, reference));
        }
    }
    out
}

/// Resolve a go-to query to a visible agent id: the first candidate
/// wins, so a worker and a reviewer on one ticket resolve to the
/// worker, like `Enter` does.
pub fn goto_target(snapshot: Option<&Snapshot>, query: &str, fold_ended: bool) -> Option<String> {
    goto_candidates(snapshot, query, fold_ended)
        .into_iter()
        .next()
        .map(|(id, _)| id)
}

/// Whether one visible row is a fuzzy match for the needle: the
/// agent id or the ticket ref contains it, case-insensitively.
fn is_fuzzy_match(row: &crate::model::AgentRow, needle: &str, reference: &str, id: &str) -> bool {
    if id.to_lowercase().contains(needle) || reference.to_lowercase().contains(needle) {
        return true;
    }
    let number = row.number.map(|n| n.to_string()).unwrap_or_default();
    let repo = row.repo.as_deref().unwrap_or("").to_lowercase();
    if let Some((repo_part, number_part)) = needle.split_once('#') {
        (repo_part.is_empty() || repo.contains(repo_part))
            && (number_part.is_empty() || number.contains(number_part))
    } else {
        number.contains(needle)
    }
}

/// The exact pass over every visible row: a bare number, or a
/// `repo#number` pair. Folded ended rows never resolve, so they
/// never list either.
fn goto_exact_all(
    doc: &crate::model::Snapshot,
    query: &str,
    fold_ended: bool,
) -> Vec<(String, String)> {
    let (repo, number) = if let Some((repo, number)) = query.split_once('#') {
        (Some(repo), number.parse::<u64>().ok())
    } else {
        (None, query.parse::<u64>().ok())
    };
    let Some(number) = number else {
        return Vec::new();
    };
    let mut out = Vec::new();
    for row in home::agent_rows(doc, fold_ended) {
        if row.number != Some(number) {
            continue;
        }
        if let Some(want) = repo {
            if row.repo.as_deref() != Some(want) {
                continue;
            }
        }
        let Some(id) = row.id.clone().filter(|id| !id.is_empty()) else {
            continue;
        };
        out.push((id, crate::home::ticket_ref(row)));
    }
    out
}

/// The fuzzy pass over every visible row: substring matching over
/// the agent id and the ticket ref, so a prefix like `4` still
/// jumps instead of staying quiet.
fn goto_fuzzy_all(
    doc: &crate::model::Snapshot,
    query: &str,
    fold_ended: bool,
) -> Vec<(String, String)> {
    let needle = query.to_lowercase();
    let mut out = Vec::new();
    for row in home::agent_rows(doc, fold_ended) {
        let Some(id) = row.id.clone().filter(|id| !id.is_empty()) else {
            continue;
        };
        let reference = crate::home::ticket_ref(row);
        if is_fuzzy_match(row, &needle, &reference, &id) {
            out.push((id, reference));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{AgentRow, NeedsYouItem, Section};

    fn doc() -> Snapshot {
        Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![
                    NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        title: Some("Choose a cache layout".to_string()),
                        why: Some("An Options block asks for a decision.".to_string()),
                        do_: Some("Answer on the ticket.".to_string()),
                        ..Default::default()
                    },
                    NeedsYouItem {
                        kind: Some("doctor".to_string()),
                        ref_: Some("deps:example-tool".to_string()),
                        title: Some("A stale lockfile".to_string()),
                        ..Default::default()
                    },
                ],
                ..Default::default()
            })),
            agents: Some(Section::Data(vec![
                AgentRow {
                    id: Some("agent-a9".to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(41),
                    role: Some("worker".to_string()),
                    status: Some("lost".to_string()),
                    ..Default::default()
                },
                AgentRow {
                    id: Some("agent-b2".to_string()),
                    repo: Some("repo-b".to_string()),
                    number: Some(7),
                    role: Some("worker".to_string()),
                    status: Some("running".to_string()),
                    ..Default::default()
                },
                AgentRow {
                    id: Some("agent-a0".to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(40),
                    role: Some("worker".to_string()),
                    status: Some("ended".to_string()),
                    ..Default::default()
                },
            ])),
            ..Default::default()
        }
    }

    #[test]
    fn an_empty_query_matches_nothing() {
        assert_eq!(matches_for(Some(&doc()), "", true), Vec::new());
        assert_eq!(matches_for(None, "repo", true), Vec::new());
    }

    #[test]
    fn brackets_match_literally() {
        let titled = Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![
                    NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        title: Some("fix (flaky) [unit] layout".to_string()),
                        ..Default::default()
                    },
                    NeedsYouItem {
                        kind: Some("stuck".to_string()),
                        ref_: Some("repo-b#7".to_string()),
                        title: Some("a plain title".to_string()),
                        ..Default::default()
                    },
                ],
                ..Default::default()
            })),
            ..Default::default()
        };
        // Matching is a literal substring over the cleaned display
        // text, never a pattern: `[` and `(` find the row carrying
        // them and match nothing else.
        assert_eq!(
            matches_for(Some(&titled), "(", false),
            vec![Hit::Need(0)],
            "an open paren matches literally"
        );
        assert_eq!(
            matches_for(Some(&titled), "[unit]", false),
            vec![Hit::Need(0)],
            "brackets match literally"
        );
        assert_eq!(
            matches_for(Some(&titled), "plain", false),
            vec![Hit::Need(1)]
        );
    }

    #[test]
    fn the_displayed_kind_word_is_searchable() {
        // The haystack carries the displayed kind title ("Decision",
        // never the raw `decision` key) and the displayed status
        // word: searching the words the panes show finds the rows.
        assert_eq!(
            matches_for(Some(&doc()), "decision", false),
            vec![Hit::Need(0)],
            "the displayed kind title matches, not the raw key"
        );
        assert_eq!(
            matches_for(Some(&doc()), "lost", false),
            vec![Hit::Agent("agent-a9".to_string())],
            "the status word the cell prints is searchable"
        );
    }

    #[test]
    fn matches_run_needs_first_then_agents_in_snapshot_order() {
        let hits = matches_for(Some(&doc()), "repo-a", true);
        assert_eq!(
            hits,
            vec![Hit::Need(0), Hit::Agent("agent-a9".to_string()),],
            "needs-you hits come first, agent rows keep snapshot order"
        );
    }

    #[test]
    fn matching_is_case_insensitive_and_covers_why_and_role() {
        assert_eq!(
            matches_for(Some(&doc()), "OPTIONS", true),
            vec![Hit::Need(0)],
            "why text matches case-insensitively"
        );
        assert_eq!(
            matches_for(Some(&doc()), "WORKER", true),
            vec![
                Hit::Agent("agent-a9".to_string()),
                Hit::Agent("agent-b2".to_string()),
            ],
            "roles match case-insensitively"
        );
    }

    #[test]
    fn agents_match_on_project_and_starter_word() {
        let doc = Snapshot {
            agents: Some(Section::Data(vec![
                AgentRow {
                    id: Some("hand-3".to_string()),
                    project: Some("proj-hand".to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(41),
                    role: Some("worker".to_string()),
                    status: Some("running".to_string()),
                    ..Default::default()
                },
                AgentRow {
                    id: Some("agent-9".to_string()),
                    project: Some("proj-loop".to_string()),
                    repo: Some("repo-b".to_string()),
                    number: Some(7),
                    role: Some("worker".to_string()),
                    status: Some("running".to_string()),
                    ..Default::default()
                },
            ])),
            ..Default::default()
        };
        assert_eq!(
            matches_for(Some(&doc), "proj-hand", true),
            vec![Hit::Agent("hand-3".to_string())],
            "the ticket's project is searchable"
        );
        assert_eq!(
            matches_for(Some(&doc), "hand", true),
            vec![Hit::Agent("hand-3".to_string())],
            "the starter word is searchable"
        );
        assert_eq!(
            matches_for(Some(&doc), "mystery", true),
            Vec::new(),
            "an unknown starter matches no row"
        );
    }

    #[test]
    fn the_server_starter_word_is_searchable_over_the_prefix() {
        // A hand launch under a loop-shaped id answers to "hand",
        // the snapshot's word, not the prefix the id suggests.
        let doc = Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-a9".to_string()),
                project: Some("proj-a".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                started_by: Some("hand".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        };
        assert_eq!(
            matches_for(Some(&doc), "hand", true),
            vec![Hit::Agent("agent-a9".to_string())],
            "the server starter word matches over the id prefix"
        );
        assert_eq!(
            matches_for(Some(&doc), "loop", true),
            Vec::new(),
            "the misleading prefix word matches nothing"
        );
    }

    #[test]
    fn matching_hides_nothing_and_keeps_snapshot_order() {
        let before: Vec<_> = home::agent_rows(&doc(), true)
            .iter()
            .filter_map(|row| row.id.clone())
            .collect();
        let _ = matches_for(Some(&doc()), "worker", true);
        let after: Vec<_> = home::agent_rows(&doc(), true)
            .iter()
            .filter_map(|row| row.id.clone())
            .collect();
        assert_eq!(before, after, "search never hides or re-sorts rows");
        assert_eq!(before, vec!["agent-a9", "agent-b2"]);
    }

    #[test]
    fn the_fold_stays_folded_while_searching() {
        assert!(
            matches_for(Some(&doc()), "ended", true).is_empty(),
            "a folded ended row is no hit"
        );
        assert_eq!(
            matches_for(Some(&doc()), "ended", false),
            vec![Hit::Agent("agent-a0".to_string())],
            "unfolded rows match again"
        );
    }

    #[test]
    fn match_spans_find_case_insensitive_occurrences() {
        assert_eq!(match_spans("worker", "WORK"), vec![(0, 4)]);
        assert_eq!(match_spans("repo-a#41 running", "repo"), vec![(0, 4)]);
        assert_eq!(match_spans("aaa", "a"), vec![(0, 1), (1, 2), (2, 3)]);
        assert_eq!(match_spans("worker", ""), Vec::new());
        assert_eq!(match_spans("worker", "zzz"), Vec::new());
        assert_eq!(match_spans("○ repo-a#40 ended", "repo-a#40"), vec![(2, 11)]);
    }

    #[test]
    fn match_spans_index_the_original_chars() {
        // `İ` (U+0130) lowercases to two chars (`i` plus a combining
        // dot), so a lowercased copy runs one char longer than the
        // line: indexes from that copy would slice the wrong span
        // here, or run past the end and panic the draw path. The
        // spans stay native to the line instead.
        let line = "İ worker";
        let spans = match_spans(line, "worker");
        assert_eq!(spans, vec![(2, 8)]);
        // Every span slices the original chars, exactly as
        // `row_line` slices them: no wrong span, no panic.
        let chars: Vec<char> = line.chars().collect();
        for (start, end) in &spans {
            let _ = &chars[*start..*end];
        }
        assert_eq!(match_spans("İ", "İ"), vec![(0, 1)]);
        assert_eq!(match_spans("İ", "i\u{307}"), vec![(0, 1)]);
    }

    #[test]
    fn next_and_prev_wrap_around() {
        assert_eq!(next_index(0, 0), 0);
        assert_eq!(prev_index(0, 0), 0);
        assert_eq!(next_index(3, 2), 0);
        assert_eq!(prev_index(3, 0), 2);
        assert_eq!(next_index(3, 0), 1);
        assert_eq!(prev_index(3, 2), 1);
    }

    #[test]
    fn every_command_parses_to_its_action() {
        assert_eq!(parse_command("q"), Command::Quit);
        assert_eq!(parse_command(":q"), Command::Quit);
        assert_eq!(
            parse_command("theme dark"),
            Command::Theme("dark".to_string())
        );
        assert_eq!(
            parse_command(":theme light"),
            Command::Theme("light".to_string())
        );
        assert_eq!(
            parse_command("theme auto"),
            Command::Theme("auto".to_string())
        );
        assert_eq!(parse_command("ascii"), Command::Ascii);
        assert_eq!(parse_command("help"), Command::Help);
        assert_eq!(parse_command("agents"), Command::Agents);
        assert_eq!(parse_command(":agents"), Command::Agents);
        assert_eq!(
            parse_command("42"),
            Command::GoTo("42".to_string()),
            "a bare number is a go-to query"
        );
        assert_eq!(
            parse_command("repo-a#41"),
            Command::GoTo("repo-a#41".to_string())
        );
        assert_eq!(
            parse_command("agent-a9"),
            Command::GoTo("agent-a9".to_string()),
            "any non-command text is a go-to query, never silence"
        );
        assert_eq!(
            parse_command("frobnicate"),
            Command::GoTo("frobnicate".to_string()),
            "an unknown word lists candidates instead of staying quiet"
        );
    }

    #[test]
    fn bad_commands_stay_quiet() {
        assert_eq!(
            parse_command(""),
            Command::Unknown(String::new()),
            "an empty submit stays quiet"
        );
    }

    #[test]
    fn a_bare_theme_answers_instead_of_staying_quiet() {
        // A bare `:theme` with no name is a go-to query like any
        // other non-command text, so the no-match line answers (or
        // a row named like it jumps) instead of silence.
        assert_eq!(
            parse_command("theme"),
            Command::GoTo("theme".to_string()),
            "a bare theme with no name answers, never silent"
        );
        assert_eq!(parse_command(":theme"), Command::GoTo("theme".to_string()));
    }

    #[test]
    fn theme_needs_a_word_boundary_and_a_valid_name() {
        assert_eq!(
            parse_command("theme-9"),
            Command::GoTo("theme-9".to_string()),
            "an agent id starting with theme stays a go-to query"
        );
        assert_eq!(
            parse_command("themes"),
            Command::GoTo("themes".to_string()),
            "a longer word starting with theme stays a go-to query"
        );
        assert_eq!(
            parse_command("theme neon"),
            Command::GoTo("theme neon".to_string()),
            "an unknown theme name answers with the no-match line, never silence"
        );
        assert_eq!(
            parse_command("theme dark extra"),
            Command::GoTo("theme dark extra".to_string()),
            "extra words stay a go-to query instead of a silent theme"
        );
        assert_eq!(
            parse_command("theme  dark"),
            Command::Theme("dark".to_string()),
            "extra space still switches the theme"
        );
    }

    #[test]
    fn go_to_resolves_numbers_and_refs_to_visible_rows() {
        let doc = doc();
        assert_eq!(
            goto_target(Some(&doc), "41", true),
            Some("agent-a9".to_string())
        );
        assert_eq!(
            goto_target(Some(&doc), "repo-a#41", true),
            Some("agent-a9".to_string())
        );
        assert_eq!(
            goto_target(Some(&doc), "repo-b#41", true),
            None,
            "the repo must match too"
        );
        assert_eq!(
            goto_target(Some(&doc), "999", true),
            None,
            "an unknown number stays quiet"
        );
        assert_eq!(
            goto_target(Some(&doc), "40", true),
            None,
            "a folded ended row is no target"
        );
        assert_eq!(
            goto_target(Some(&doc), "40", false),
            Some("agent-a0".to_string()),
            "unfolded rows resolve again"
        );
        assert_eq!(goto_target(None, "41", true), None);
    }

    #[test]
    fn candidates_list_every_match_in_jump_order() {
        // `:4` lists both tickets whose ref contains it, exact
        // matches first, each in snapshot order.
        let doc = doc();
        let candidates = goto_candidates(Some(&doc), "4", true);
        assert_eq!(
            candidates,
            vec![("agent-a9".to_string(), "repo-a#41".to_string())],
            "a prefix lists the visible tickets containing it"
        );
        assert_eq!(
            goto_candidates(Some(&doc), "4", false),
            vec![
                ("agent-a9".to_string(), "repo-a#41".to_string()),
                ("agent-a0".to_string(), "repo-a#40".to_string()),
            ],
            "unfolded rows join the list in snapshot order"
        );
        // An id substring lists its row too.
        assert_eq!(
            goto_candidates(Some(&doc), "agent-a9", true),
            vec![("agent-a9".to_string(), "repo-a#41".to_string())]
        );
        // A folded ended row never lists.
        assert!(
            goto_candidates(Some(&doc), "40", true).is_empty(),
            "folded rows list nothing"
        );
        assert_eq!(
            goto_candidates(Some(&doc), "40", false),
            vec![("agent-a0".to_string(), "repo-a#40".to_string())]
        );
        // No match lists nothing, and the jump target stays quiet.
        assert!(goto_candidates(Some(&doc), "zzz", true).is_empty());
        assert_eq!(goto_target(Some(&doc), "zzz", true), None);
        assert!(goto_candidates(None, "4", true).is_empty());
        assert!(goto_candidates(Some(&doc), "", true).is_empty());
        // The jump target is always the first candidate.
        for query in ["41", "4", "repo-a#41", "agent-b2", "repo-b#"] {
            let first = goto_candidates(Some(&doc), query, true)
                .into_iter()
                .next()
                .map(|(id, _)| id);
            assert_eq!(
                goto_target(Some(&doc), query, true),
                first,
                "the target is the first candidate for {query:?}"
            );
        }
    }

    #[test]
    fn go_to_falls_back_to_fuzzy_substrings() {
        let doc = doc();
        assert_eq!(
            goto_target(Some(&doc), "4", true),
            Some("agent-a9".to_string()),
            "a bare prefix jumps to the first visible row whose number contains it"
        );
        assert_eq!(
            goto_target(Some(&doc), "repo-a#4", true),
            Some("agent-a9".to_string()),
            "a repo prefix with a number fragment jumps too"
        );
        assert_eq!(
            goto_target(Some(&doc), "repo-b#", true),
            Some("agent-b2".to_string()),
            "a bare repo with an empty number part lists that repo first"
        );
        assert_eq!(
            goto_target(Some(&doc), "7", true),
            Some("agent-b2".to_string()),
            "an exact number still wins over the fuzzy pass"
        );
        assert_eq!(
            goto_target(Some(&doc), "40", true),
            None,
            "fuzzy never revives a folded ended row"
        );
        assert_eq!(
            goto_target(Some(&doc), "zzz", true),
            None,
            "no candidate stays quiet"
        );
        assert_eq!(goto_target(Some(&doc), "", true), None);
    }
}
