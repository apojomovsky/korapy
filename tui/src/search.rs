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
}

/// The `:` command line: its buffer and whether keystrokes edit it.
#[derive(Debug, Default, Clone)]
pub struct CommandState {
    /// The text after the `:`.
    pub buffer: String,
    /// While true, keystrokes edit the buffer instead of acting.
    pub editing: bool,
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
    /// `:help`: open the help overlay.
    Help,
    /// A go-to query (`:42`, `:repo-a#41`): jump to that ticket.
    GoTo(String),
    /// Anything else: stay quiet.
    Unknown(String),
}

/// Lowercased haystack for one needs-you item: kind, ref, title, why
/// and do, so every word the pane shows is searchable.
fn need_haystack(item: &crate::model::NeedsYouItem) -> String {
    [
        item.kind.as_deref().unwrap_or(""),
        item.ref_.as_deref().unwrap_or(""),
        item.title.as_deref().unwrap_or(""),
        item.why.as_deref().unwrap_or(""),
        item.do_.as_deref().unwrap_or(""),
    ]
    .join(" ")
    .to_lowercase()
}

/// Lowercased haystack for one agent row: id, ticket ref, role and
/// the server-sent status word.
fn agent_haystack(row: &crate::model::AgentRow) -> String {
    let reference = match (row.repo.as_deref(), row.number) {
        (Some(repo), Some(number)) => format!("{repo}#{number}"),
        _ => String::new(),
    };
    [
        row.id.as_deref().unwrap_or(""),
        &reference,
        row.role.as_deref().unwrap_or(""),
        row.status.as_deref().unwrap_or(""),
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
pub fn match_spans(line: &str, query: &str) -> Vec<(usize, usize)> {
    if query.is_empty() {
        return Vec::new();
    }
    let lower_line: Vec<char> = line.to_lowercase().chars().collect();
    let needle: Vec<char> = query.to_lowercase().chars().collect();
    if needle.is_empty() || needle.len() > lower_line.len() {
        return Vec::new();
    }
    let mut spans = Vec::new();
    let mut at = 0;
    while at + needle.len() <= lower_line.len() {
        if lower_line[at..at + needle.len()] == needle[..] {
            spans.push((at, at + needle.len()));
            at += needle.len();
        } else {
            at += 1;
        }
    }
    spans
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

/// Parse one submitted `:` line. A leading `:` is tolerated so the
/// parser and the editing buffer agree on the shape.
pub fn parse_command(input: &str) -> Command {
    let text = input.strip_prefix(':').unwrap_or(input).trim();
    if text == "q" || text == "quit" {
        return Command::Quit;
    }
    if text == "ascii" {
        return Command::Ascii;
    }
    if text == "help" {
        return Command::Help;
    }
    if let Some(name) = text.strip_prefix("theme") {
        let name = name.trim();
        if ["dark", "light", "auto"].contains(&name) {
            return Command::Theme(name.to_string());
        }
        return Command::Unknown(text.to_string());
    }
    if !text.is_empty() && (text.chars().all(|c| c.is_ascii_digit()) || text.contains('#')) {
        return Command::GoTo(text.to_string());
    }
    Command::Unknown(text.to_string())
}

/// Resolve a go-to query to a visible agent id: `42` matches number
/// 42 in any repo, `repo-a#41` matches that ticket exactly. When no
/// row matches exactly, a fuzzy substring pass runs instead: `4`
/// matches the first visible row whose number contains `4`, and
/// `repo#4` matches the first visible row whose repo contains `repo`
/// and whose number contains `4`. The first visible row in snapshot
/// order wins either way, so a worker and a reviewer on one ticket
/// resolve to the worker, like `Enter` does.
pub fn goto_target(snapshot: Option<&Snapshot>, query: &str, fold_ended: bool) -> Option<String> {
    let doc = snapshot?;
    let query = query.trim();
    if let Some(id) = goto_exact(doc, query, fold_ended) {
        return Some(id);
    }
    goto_fuzzy(doc, query, fold_ended)
}

/// The exact pass: a bare number, or a `repo#number` pair.
fn goto_exact(doc: &crate::model::Snapshot, query: &str, fold_ended: bool) -> Option<String> {
    let (repo, number) = if let Some((repo, number)) = query.split_once('#') {
        (Some(repo), number.parse::<u64>().ok()?)
    } else {
        (None, query.parse::<u64>().ok()?)
    };
    for row in home::agent_rows(doc, fold_ended) {
        if row.number != Some(number) {
            continue;
        }
        if let Some(want) = repo {
            if row.repo.as_deref() != Some(want) {
                continue;
            }
        }
        if let Some(id) = row.id.clone() {
            if !id.is_empty() {
                return Some(id);
            }
        }
    }
    None
}

/// The fuzzy pass: substring matching over the ticket ref, so a
/// prefix like `4` still jumps instead of staying quiet.
fn goto_fuzzy(doc: &crate::model::Snapshot, query: &str, fold_ended: bool) -> Option<String> {
    if query.is_empty() {
        return None;
    }
    let needle = query.to_lowercase();
    for row in home::agent_rows(doc, fold_ended) {
        let number = row.number.map(|n| n.to_string()).unwrap_or_default();
        let repo = row.repo.as_deref().unwrap_or("").to_lowercase();
        let matched = if let Some((repo_part, number_part)) = needle.split_once('#') {
            (repo_part.is_empty() || repo.contains(repo_part))
                && (number_part.is_empty() || number.contains(number_part))
        } else {
            number.contains(&needle) || format!("{repo}#{number}").contains(&needle)
        };
        if !matched {
            continue;
        }
        if let Some(id) = row.id.clone() {
            if !id.is_empty() {
                return Some(id);
            }
        }
    }
    None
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
        assert_eq!(
            parse_command("42"),
            Command::GoTo("42".to_string()),
            "a bare number is a go-to query"
        );
        assert_eq!(
            parse_command("repo-a#41"),
            Command::GoTo("repo-a#41".to_string())
        );
    }

    #[test]
    fn bad_commands_stay_quiet() {
        assert_eq!(
            parse_command(""),
            Command::Unknown(String::new()),
            "an empty submit stays quiet"
        );
        assert_eq!(
            parse_command("theme neon"),
            Command::Unknown("theme neon".to_string()),
            "an unknown theme stays quiet"
        );
        assert_eq!(
            parse_command("frobnicate"),
            Command::Unknown("frobnicate".to_string())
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
