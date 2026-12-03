//! The peek slot: T3 owns the peek text and follow pin.
//!
//! The worker in `main` owns the peek cadence (a 150 ms debounce on
//! selection change, a 3 s refresh while the pane is live, zero calls
//! otherwise); this module owns the pure half: the follow pin, the
//! scroll offset, the ticket+role parsing, the fetch fold, the pane
//! text, and the worker's due decision. `update` stays pure: time
//! arrives as `Instant` arguments the worker passes in.

use std::time::{Duration, Instant};

use crate::app::{App, Effect, Screen};
use crate::client::ClientError;
use crate::keys::Action;
use crate::model::{PeekDoc, Snapshot};

/// Debounce: a new selection must rest this long before a follow
/// fetch fires, so rapid `j`/`k` motion costs one call, not one per
/// row (ticket 1176).
pub const DEBOUNCE: Duration = Duration::from_millis(150);
/// Refresh cadence while the peek pane is live: one call per target
/// at most this often (ticket 1176).
pub const REFRESH: Duration = Duration::from_secs(3);
/// Lines one half-page scroll moves. The core never sees the
/// terminal size, so a half page is a fixed step, not a fraction of
/// the frame.
pub const HALF_PAGE: usize = 10;

/// The ticket and role the peek pane shows: the address of one
/// `GET /v1/peek` call.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct PeekTarget {
    /// The ticket repo.
    pub repo: String,
    /// The ticket number.
    pub number: u64,
    /// The agent role; `None` sends no `role` query value.
    pub role: Option<String>,
}

/// The peek pane state: whether peek follows the selection, what it
/// shows, and where the scroll sits.
#[derive(Debug)]
pub struct PeekState {
    /// Whether peek follows the selection (`p` toggles, `G`
    /// re-pins). Paused keeps the held target and still refreshes
    /// it; it only stops retargeting on selection change.
    pub following: bool,
    /// The line offset into the shown document.
    pub scroll: usize,
    /// The target currently displayed, if any.
    pub shown: Option<PeekTarget>,
    /// The last good document, if any.
    pub doc: Option<PeekDoc>,
    /// Whether the last fetch for the shown target failed. A miss
    /// degrades only this pane; the Home panes keep their as-of
    /// time.
    pub miss: bool,
}

/// The worker's peek bookkeeping: what it last fetched, what changed
/// recently, and when. All timing decisions stay in `peek_due` so
/// tests pin them with explicit `Instant`s and no sleeping thread.
#[derive(Debug, Default)]
pub struct PeekPoll {
    /// The target the last fetch went out for.
    sent: Option<PeekTarget>,
    /// A changed target waiting out the debounce, with the moment it
    /// changed.
    pending_since: Option<(PeekTarget, Instant)>,
    /// The moment of the last fetch, for the refresh cadence.
    fetched_at: Option<Instant>,
}

impl Default for PeekState {
    fn default() -> Self {
        PeekState {
            // Peek follows the selection out of the box (`p` pauses,
            // `G` pins it again); with no selection that resolves to
            // no target and costs zero calls.
            following: true,
            scroll: 0,
            shown: None,
            doc: None,
            miss: false,
        }
    }
}

/// Parse the selected agent id into a peek target: the row's ticket
/// repo and number plus its role, so a worker and a reviewer on one
/// ticket address different peeks. A row missing its ticket address
/// (or an id naming no row) addresses nothing and costs zero calls.
pub fn parse_selected(snapshot: &Snapshot, selected: &str) -> Option<PeekTarget> {
    let rows = match snapshot.agents.as_ref()? {
        crate::model::Section::Data(rows) => rows,
        crate::model::Section::Error { .. } => return None,
    };
    let row = rows
        .iter()
        .find(|row| row.id.as_deref() == Some(selected))?;
    Some(PeekTarget {
        repo: row.repo.clone()?,
        number: row.number?,
        role: row.role.clone(),
    })
}

/// Resolve the target the pane should show: the selection while
/// following, the held target while paused.
pub fn resolve_target(
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    state: &PeekState,
) -> Option<PeekTarget> {
    if state.following {
        parse_selected(snapshot?, selected?)
    } else {
        state.shown.clone()
    }
}

/// The worker's ask for one tick: the target to keep fresh, or `None`
/// for zero calls. The pane is live on Home and the agent view (an
/// API refusal already drops the snapshot, so a refused server
/// resolves to no target here with no extra check).
pub fn ask_for(app: &App) -> Option<PeekTarget> {
    match app.screen {
        Screen::Home | Screen::Agent => {
            resolve_target(app.snapshot.as_ref(), app.selected.as_deref(), &app.peek)
        }
    }
}

/// Whether an action scrolls the peek pane when it holds focus.
/// Search matches (`n`/`N`) belong to T5, not to this set.
pub fn is_scroll_action(action: Action) -> bool {
    matches!(
        action,
        Action::MoveUp
            | Action::MoveDown
            | Action::MoveCount(_)
            | Action::FirstRow
            | Action::LastRow
            | Action::HalfUp
            | Action::HalfDown
    )
}

/// Re-pin peek to the selection: `G` follows again wherever focus
/// sits. Idempotent: already following stays following, and the
/// worker fetches only when the resolved target actually changed.
pub fn refollow(state: &mut PeekState) {
    state.following = true;
}

/// Fold one peek answer into the pane state. Pure: the caller
/// performs the IO and hands the answer over. A stale answer (its
/// target no longer the resolved one) is dropped; the worker's next
/// tick fetches the current target instead.
pub fn on_fetched(
    state: &mut PeekState,
    target: &PeekTarget,
    result: Result<PeekDoc, ClientError>,
    current: Option<&PeekTarget>,
) {
    if current != Some(target) {
        return;
    }
    match result {
        Ok(doc) if doc.state == "ready" => {
            if state.shown.as_ref() != Some(target) {
                state.scroll = 0;
            }
            state.shown = Some(target.clone());
            state.doc = Some(doc);
            state.miss = false;
            clamp_scroll(state);
        }
        Ok(_) => {
            // A 200 with no ready state (the server's
            // `not-available`): the pane states the miss, never an
            // empty pane.
            state.shown = Some(target.clone());
            state.doc = None;
            state.miss = false;
            state.scroll = 0;
        }
        Err(_) => {
            // A failed fetch degrades only this pane: the miss
            // wording replaces the body until the refresh restores
            // it.
            state.shown = Some(target.clone());
            state.doc = None;
            state.miss = true;
            state.scroll = 0;
        }
    }
}

/// Record an out-of-band fetch for one target (the explicit `r`
/// refresh the worker performs off the event loop): the cadence
/// counts it exactly like a worker fetch, so the next tick does not
/// fire back-to-back for the same target. Pure, like `peek_due`.
pub fn note_fetched(poll: &mut PeekPoll, target: PeekTarget, now: Instant) {
    poll.sent = Some(target);
    poll.pending_since = None;
    poll.fetched_at = Some(now);
}

/// Decide whether the worker fetches on this tick. Pure: the worker
/// passes its bookkeeping, the mirrored ask, and `Instant::now`.
/// A changed target waits out the debounce; an unchanged one
/// refreshes on the cadence; no ask resets the bookkeeping for zero
/// calls.
pub fn peek_due(poll: &mut PeekPoll, ask: Option<PeekTarget>, now: Instant) -> Option<PeekTarget> {
    let Some(target) = ask else {
        poll.sent = None;
        poll.pending_since = None;
        poll.fetched_at = None;
        return None;
    };
    if poll.sent.as_ref() != Some(&target) {
        match &poll.pending_since {
            Some((pending, since)) if pending == &target => {
                if now.duration_since(*since) >= DEBOUNCE {
                    poll.sent = Some(target.clone());
                    poll.pending_since = None;
                    poll.fetched_at = Some(now);
                    return Some(target);
                }
            }
            _ => {
                poll.pending_since = Some((target.clone(), now));
            }
        }
        return None;
    }
    poll.pending_since = None;
    match poll.fetched_at {
        Some(at) if now.duration_since(at) < REFRESH => None,
        _ => {
            poll.fetched_at = Some(now);
            Some(target)
        }
    }
}

/// Clamp the scroll offset into the shown document (no document
/// pins the offset at zero).
fn clamp_scroll(state: &mut PeekState) {
    let len = state.doc.as_ref().map(|doc| doc.lines.len()).unwrap_or(0);
    state.scroll = state.scroll.min(len.saturating_sub(1));
}

/// The label for a target: `repo-a#41 worker`, or `repo-a#41` with no
/// role.
pub fn label(target: &PeekTarget) -> String {
    match &target.role {
        Some(role) => format!("{}#{} {role}", target.repo, target.number),
        None => format!("{}#{}", target.repo, target.number),
    }
}

/// The pane title: the target plus the follow word, or the no-ticket
/// wording when nothing is addressed.
pub fn title_for(target: Option<&PeekTarget>, following: bool) -> String {
    match target {
        Some(target) => crate::words::peek_title(&label(target), following),
        None => crate::words::PEEK_NO_TICKET.to_string(),
    }
}

/// The pane body lines for the state: the scrolled document, the
/// miss wording, the unavailable wording, or nothing when no ticket
/// is addressed. Every line runs through the shared sanitiser, so
/// agent text can never move the cursor.
pub fn body_for(state: &PeekState) -> Vec<String> {
    if state.miss {
        let target = state.shown.as_ref().map(label);
        // The label carries server-supplied repo and role text, so
        // the miss line runs through the same clean as every other
        // line: control bytes in a ticket address can never reach the
        // terminal through it.
        return vec![crate::render::clean(&crate::words::peek_miss(
            target.as_deref(),
        ))];
    }
    match state.doc.as_ref() {
        Some(doc) => doc.lines.iter().map(render_line).collect(),
        None if state.shown.is_some() => {
            let target = state.shown.as_ref().map(label);
            vec![crate::render::clean(&crate::words::peek_unavailable(
                target.as_deref().unwrap_or(""),
            ))]
        }
        None => Vec::new(),
    }
}

/// One peek line: the local-offset stamp and one capped line.
fn render_line(line: &crate::model::PeekLine) -> String {
    crate::render::clean(&format!("{} {}", line.at, line.text))
}

/// The pane text: the title plus the scrolled body window, each line
/// cut to the visible width so a narrow terminal never wraps the
/// pane. `render_peek` calls this with the pane width.
pub fn render(state: &PeekState, width: usize) -> Vec<String> {
    let mut out = vec![truncate(
        &crate::render::clean(&title_for(state.shown.as_ref(), state.following)),
        width,
    )];
    let body = body_for(state);
    let start = state.scroll.min(body.len());
    out.extend(body[start..].iter().map(|line| truncate(line, width)));
    out
}

/// Cut one line to the visible width (a zero width keeps nothing).
fn truncate(line: &str, width: usize) -> String {
    if line.chars().count() <= width {
        line.to_string()
    } else {
        line.chars().take(width).collect()
    }
}

/// Scroll by a signed line count: negative climbs, positive
/// descends, clamped into the document. Dispatch routes counted
/// motions here with their direction intact, so `5k` climbs five
/// lines while `5j` descends five.
pub fn scroll_by(state: &mut PeekState, delta: i64) {
    if delta < 0 {
        state.scroll = state.scroll.saturating_sub(delta.unsigned_abs() as usize);
    } else {
        state.scroll = state.scroll.saturating_add(delta as usize);
        clamp_scroll(state);
    }
}

/// Handle one peek-group action. T3 owns the peek fetch and text:
/// the follow pin toggles, scroll motions move the offset, every
/// other group row stays quiet. `current` is the selection's target
/// once re-following (the caller resolves it): a re-follow onto the
/// already shown target keeps the reader's place, and only a changed
/// target resets the scroll. A changed target that still awaits its
/// fetch resets again in `on_fetched`, so no scroll ever carries over.
pub fn on_action(
    state: &mut PeekState,
    action: Action,
    current: Option<&PeekTarget>,
) -> Vec<Effect> {
    match action {
        Action::PeekFollow => {
            state.following = !state.following;
            // Retargeting (or holding) is the worker's job: it sees
            // the resolved target change on its next tick.
            if state.following && current != state.shown.as_ref() {
                state.scroll = 0;
            }
            Vec::new()
        }
        Action::MoveUp => {
            state.scroll = state.scroll.saturating_sub(1);
            Vec::new()
        }
        Action::MoveDown => {
            state.scroll = state.scroll.saturating_add(1);
            clamp_scroll(state);
            Vec::new()
        }
        Action::MoveCount(n) => {
            // A bare counted motion means down (`5j` scrolls five
            // lines). Counted climbs arrive through `scroll_by`
            // instead, which keeps the direction dispatch resolved.
            scroll_by(state, n as i64);
            Vec::new()
        }
        Action::FirstRow => {
            state.scroll = 0;
            Vec::new()
        }
        Action::LastRow => {
            state.scroll = usize::MAX;
            clamp_scroll(state);
            Vec::new()
        }
        Action::HalfUp => {
            state.scroll = state.scroll.saturating_sub(HALF_PAGE);
            Vec::new()
        }
        Action::HalfDown => {
            state.scroll = state.scroll.saturating_add(HALF_PAGE);
            clamp_scroll(state);
            Vec::new()
        }
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{PeekLine, Section};

    fn target() -> PeekTarget {
        PeekTarget {
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        }
    }

    fn snapshot_with(rows: Vec<crate::model::AgentRow>) -> Snapshot {
        Snapshot {
            agents: Some(Section::Data(rows)),
            ..Default::default()
        }
    }

    fn agent_row(id: &str, repo: &str, number: u64, role: &str) -> crate::model::AgentRow {
        crate::model::AgentRow {
            id: Some(id.to_string()),
            repo: Some(repo.to_string()),
            number: Some(number),
            role: Some(role.to_string()),
            ..Default::default()
        }
    }

    fn ready_doc(texts: &[&str]) -> PeekDoc {
        PeekDoc {
            state: "ready".to_string(),
            lines: texts
                .iter()
                .enumerate()
                .map(|(i, text)| PeekLine {
                    at: format!("19:40:{i:02}"),
                    text: text.to_string(),
                })
                .collect(),
            truncated: false,
        }
    }

    #[test]
    fn peek_follows_the_selection_by_default() {
        assert!(PeekState::default().following);
    }

    #[test]
    fn p_toggles_the_follow_pin() {
        let mut state = PeekState::default();
        assert!(state.following);
        on_action(&mut state, Action::PeekFollow, Some(&target()));
        assert!(!state.following);
        on_action(&mut state, Action::PeekFollow, Some(&target()));
        assert!(state.following);
    }

    #[test]
    fn refollowing_without_a_moved_selection_keeps_the_scroll() {
        // Paused on a ticket deep in its document, the selection never
        // moved: pressing `p` re-follows but the worker fetches nothing
        // (the target is unchanged and the refresh window holds), so the
        // reader's place must survive.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        on_action(&mut state, Action::PeekFollow, Some(&target()));
        assert!(state.following);
        assert_eq!(state.scroll, 2, "a no-op re-follow keeps the scroll");
    }

    #[test]
    fn refollowing_onto_a_moved_selection_resets_the_scroll() {
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        let other = PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_action(&mut state, Action::PeekFollow, Some(&other));
        assert!(state.following);
        assert_eq!(state.scroll, 0, "a changed target leaves no scroll behind");
    }

    #[test]
    fn pausing_keeps_the_scroll() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        on_action(&mut state, Action::PeekFollow, Some(&target()));
        assert!(!state.following);
        assert_eq!(state.scroll, 2, "pausing never moves the reader");
    }

    #[test]
    fn the_jump_row_resolves_and_stays_quiet() {
        let mut state = PeekState::default();
        assert_eq!(on_action(&mut state, Action::JumpPeek, None), Vec::new());
        assert!(state.following);
    }

    #[test]
    fn g_refollows_from_paused() {
        let mut state = PeekState::default();
        state.following = false;
        refollow(&mut state);
        assert!(state.following);
        refollow(&mut state);
        assert!(state.following, "re-following is idempotent");
    }

    #[test]
    fn selection_parses_to_ticket_role_and_number() {
        let snapshot = snapshot_with(vec![
            agent_row("agent-a9", "repo-a", 41, "worker"),
            agent_row("agent-b2", "repo-a", 41, "reviewer"),
        ]);
        assert_eq!(
            parse_selected(&snapshot, "agent-a9"),
            Some(PeekTarget {
                repo: "repo-a".to_string(),
                number: 41,
                role: Some("worker".to_string()),
            })
        );
        // A worker and a reviewer on one ticket address different
        // peeks: the role rides along.
        assert_eq!(
            parse_selected(&snapshot, "agent-b2").and_then(|t| t.role),
            Some("reviewer".to_string())
        );
    }

    #[test]
    fn selection_without_a_ticket_address_costs_zero_calls() {
        let snapshot = snapshot_with(vec![agent_row("agent-a9", "repo-a", 41, "worker")]);
        assert_eq!(parse_selected(&snapshot, "agent-unknown"), None);
        let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
        row.number = None;
        assert_eq!(
            parse_selected(&snapshot_with(vec![row]), "agent-a9"),
            None,
            "a row missing its number addresses nothing"
        );
        let errored = Snapshot {
            agents: Some(Section::Error {
                error: "boom".to_string(),
            }),
            ..Default::default()
        };
        assert_eq!(parse_selected(&errored, "agent-a9"), None);
        assert_eq!(parse_selected(&Snapshot::default(), "agent-a9"), None);
    }

    #[test]
    fn resolve_holds_while_paused() {
        let snapshot = snapshot_with(vec![agent_row("agent-a9", "repo-a", 41, "worker")]);
        let mut state = PeekState::default();
        assert_eq!(
            resolve_target(Some(&snapshot), Some("agent-a9"), &state),
            Some(target())
        );
        state.following = false;
        state.shown = Some(PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        });
        assert_eq!(
            resolve_target(Some(&snapshot), Some("agent-a9"), &state),
            state.shown,
            "paused ignores the selection and keeps the held target"
        );
    }

    fn app_with_selection_on(screen: Screen) -> App {
        let mut app = App::default();
        app.screen = screen;
        app.snapshot = Some(snapshot_with(vec![agent_row(
            "agent-a9", "repo-a", 41, "worker",
        )]));
        app.selected = Some("agent-a9".to_string());
        app
    }

    #[test]
    fn ask_on_home_follows_the_selection() {
        assert_eq!(
            ask_for(&app_with_selection_on(Screen::Home)),
            Some(target())
        );
    }

    #[test]
    fn ask_on_the_agent_screen_follows_the_selection() {
        // Full screen on Enter keeps the pane live: the Agent screen
        // asks for the same target as Home.
        assert_eq!(
            ask_for(&app_with_selection_on(Screen::Agent)),
            Some(target())
        );
    }

    #[test]
    fn ask_with_no_selection_costs_zero_calls() {
        let mut app = app_with_selection_on(Screen::Home);
        app.selected = None;
        assert_eq!(ask_for(&app), None);
        let mut agent = app_with_selection_on(Screen::Agent);
        agent.selected = None;
        assert_eq!(ask_for(&agent), None);
    }

    #[test]
    fn ask_while_paused_holds_the_target_on_either_screen() {
        for screen in [Screen::Home, Screen::Agent] {
            let mut app = app_with_selection_on(screen);
            app.peek.following = false;
            app.peek.shown = Some(PeekTarget {
                repo: "repo-b".to_string(),
                number: 7,
                role: None,
            });
            assert_eq!(ask_for(&app), app.peek.shown, "paused holds on {screen:?}");
        }
    }

    #[test]
    fn ask_after_a_refusal_costs_zero_calls() {
        // A mid-run API-major change drops the snapshot in `update`, so
        // a refused server resolves to no target here with no extra
        // check: the arm stays a plain screen match.
        let mut app = app_with_selection_on(Screen::Home);
        app.snapshot = None;
        app.footer = Some(crate::app::Footer::ApiMismatch {
            line: "refused".to_string(),
        });
        assert_eq!(ask_for(&app), None);
    }

    #[test]
    fn scroll_motions_move_the_offset() {
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b", "c", "d"]));
        on_action(&mut state, Action::MoveDown, None);
        assert_eq!(state.scroll, 1);
        on_action(&mut state, Action::MoveCount(5), None);
        assert_eq!(state.scroll, 3, "the offset clamps into the document");
        on_action(&mut state, Action::MoveDown, None);
        assert_eq!(state.scroll, 3, "scrolling never runs past the end");
        on_action(&mut state, Action::MoveUp, None);
        assert_eq!(state.scroll, 2);
        on_action(&mut state, Action::FirstRow, None);
        assert_eq!(state.scroll, 0);
        on_action(&mut state, Action::LastRow, None);
        assert_eq!(state.scroll, 3, "last row is the bottom line");
        on_action(&mut state, Action::HalfDown, None);
        assert_eq!(state.scroll, 3);
        on_action(&mut state, Action::HalfUp, None);
        assert_eq!(state.scroll, 0, "a half page from the top saturates");
    }

    #[test]
    fn a_signed_scroll_keeps_its_direction() {
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b", "c", "d", "e", "f"]));
        scroll_by(&mut state, 5);
        assert_eq!(state.scroll, 5);
        scroll_by(&mut state, -5);
        assert_eq!(state.scroll, 0, "`5k` climbs what `5j` descended");
        scroll_by(&mut state, -5);
        assert_eq!(state.scroll, 0, "a climb saturates at the top");
        scroll_by(&mut state, 50);
        assert_eq!(state.scroll, 5, "a descent clamps into the document");
    }

    #[test]
    fn a_new_target_resets_the_scroll() {
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b"]));
        state.scroll = 1;
        let other = PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(&mut state, &other, Ok(ready_doc(&["x"])), Some(&other));
        assert_eq!(state.scroll, 0);
        assert_eq!(state.shown, Some(other));
    }

    #[test]
    fn a_same_target_refresh_keeps_the_scroll() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_doc(&["a", "b", "c"])),
            Some(&target()),
        );
        assert_eq!(
            state.scroll, 2,
            "a refresh must not lose the reader's place"
        );
        assert!(!state.miss);
    }

    #[test]
    fn a_failed_fetch_states_the_miss() {
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &target(),
            Err(ClientError::Down("refused".to_string())),
            Some(&target()),
        );
        assert!(state.miss);
        assert_eq!(state.shown, Some(target()));
        let body = body_for(&state);
        assert_eq!(body.len(), 1);
        assert!(
            body[0].contains("cannot reach the server"),
            "the pane states the miss, got {body:?}"
        );
        assert!(body[0].contains("repo-a#41"), "the miss names its target");
    }

    #[test]
    fn a_not_available_answer_states_the_unavailable_wording() {
        let mut state = PeekState::default();
        let doc = PeekDoc {
            state: "not-available".to_string(),
            lines: Vec::new(),
            truncated: false,
        };
        on_fetched(&mut state, &target(), Ok(doc), Some(&target()));
        assert!(!state.miss);
        assert!(state.doc.is_none());
        let body = body_for(&state);
        assert_eq!(body.len(), 1);
        assert!(
            body[0].contains("not available"),
            "the pane states the miss, got {body:?}"
        );
    }

    #[test]
    fn a_stale_answer_is_dropped() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        let other = PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(
            &mut state,
            &target(),
            Err(ClientError::Down("x".to_string())),
            Some(&other),
        );
        assert!(!state.miss, "a stale answer changes nothing");
        assert_eq!(state.doc.as_ref().unwrap().lines.len(), 1);
    }

    #[test]
    fn no_target_reads_the_no_ticket_wording() {
        let state = PeekState::default();
        let text = render(&state, 80);
        assert_eq!(text, vec!["Peek: no ticket selected".to_string()]);
    }

    #[test]
    fn the_title_names_the_target_and_the_follow_word() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        let text = render(&state, 80);
        assert_eq!(text[0], "Peek: repo-a#41 worker (following)");
        state.following = false;
        let text = render(&state, 80);
        assert_eq!(text[0], "Peek: repo-a#41 worker (paused, G to follow)");
    }

    #[test]
    fn the_body_shows_stamp_and_text_from_the_scroll() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["first", "second"]));
        state.scroll = 1;
        let text = render(&state, 80);
        assert_eq!(text[0], "Peek: repo-a#41 worker (following)");
        assert_eq!(text[1], "19:40:01 second");
    }

    #[test]
    fn narrow_terminals_cut_lines_to_the_visible_width() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["0123456789abcdef"]));
        let text = render(&state, 10);
        assert!(
            text.iter().all(|line| line.chars().count() <= 10),
            "{text:?}"
        );
        let wide = render(&state, 80);
        assert!(wide[1].contains("0123456789abcdef"));
    }

    #[test]
    fn agent_control_bytes_never_reach_the_pane() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "t\u{7}".to_string(),
                text: "a\u{1b}b\u{0}c".to_string(),
            }],
            truncated: false,
        });
        let text = render(&state, 80);
        assert!(
            text.iter()
                .all(|line| !line.chars().any(|c| c.is_control())),
            "{text:?}"
        );
        assert!(text[1].contains("abc"));
    }

    #[test]
    fn no_ask_means_zero_calls_and_a_reset() {
        let mut poll = PeekPoll::default();
        let now = Instant::now();
        assert_eq!(peek_due(&mut poll, None, now), None);
        // After a reset a brand-new target still waits out the
        // debounce: visibility alone never storms the server.
        assert_eq!(peek_due(&mut poll, Some(target()), now), None);
    }

    #[test]
    fn a_new_selection_waits_out_the_debounce() {
        let mut poll = PeekPoll::default();
        let first = Instant::now();
        assert_eq!(peek_due(&mut poll, Some(target()), first), None);
        assert_eq!(
            peek_due(&mut poll, Some(target()), first),
            None,
            "an immediate second tick is still inside the debounce"
        );
        let rested = first + DEBOUNCE + Duration::from_millis(50);
        assert_eq!(peek_due(&mut poll, Some(target()), rested), Some(target()));
    }

    #[test]
    fn rapid_selection_changes_fetch_once() {
        let mut poll = PeekPoll::default();
        let first = Instant::now();
        assert_eq!(peek_due(&mut poll, Some(target()), first), None);
        let other = PeekTarget {
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        let moved = first + Duration::from_millis(50);
        assert_eq!(peek_due(&mut poll, Some(other.clone()), moved), None);
        // The 150 ms clock restarts at the latest change: the first
        // target never fires.
        let settled = moved + DEBOUNCE + Duration::from_millis(50);
        assert_eq!(
            peek_due(&mut poll, Some(other.clone()), settled),
            Some(other)
        );
    }

    #[test]
    fn the_miss_line_never_carries_control_bytes() {
        // A repo name with escape bytes plus a failed fetch writes
        // through the miss line: it must come out clean.
        let mut state = PeekState::default();
        let dirty = PeekTarget {
            repo: "repo\u{1b}[2J-a".to_string(),
            number: 41,
            role: Some("work\u{0}er".to_string()),
        };
        on_fetched(
            &mut state,
            &dirty,
            Err(ClientError::Down("refused".to_string())),
            Some(&dirty),
        );
        let body = body_for(&state);
        assert_eq!(body.len(), 1);
        assert!(
            body[0].chars().all(|c| !c.is_control()),
            "the miss line is cleaned, got {body:?}"
        );
        assert!(body[0].contains("cannot reach the server"));
    }

    #[test]
    fn the_unavailable_line_never_carries_control_bytes() {
        let mut state = PeekState::default();
        let dirty = PeekTarget {
            repo: "repo\u{7}-a".to_string(),
            number: 41,
            role: None,
        };
        on_fetched(
            &mut state,
            &dirty,
            Ok(PeekDoc {
                state: "not-available".to_string(),
                lines: Vec::new(),
                truncated: false,
            }),
            Some(&dirty),
        );
        let body = body_for(&state);
        assert_eq!(body.len(), 1);
        assert!(
            body[0].chars().all(|c| !c.is_control()),
            "the unavailable line is cleaned, got {body:?}"
        );
        assert!(body[0].contains("not available"));
    }

    #[test]
    fn an_explicit_refresh_counts_toward_the_cadence() {
        // An explicit `r` fetch recorded through `note_fetched`
        // holds the worker quiet for the refresh window: the next
        // tick for the same target fires nothing.
        let mut poll = PeekPoll::default();
        let first = Instant::now();
        assert_eq!(peek_due(&mut poll, Some(target()), first), None);
        let fetched = first + DEBOUNCE + Duration::from_millis(1);
        assert_eq!(peek_due(&mut poll, Some(target()), fetched), Some(target()));
        let explicit = fetched + Duration::from_secs(1);
        note_fetched(&mut poll, target(), explicit);
        let tick = explicit + REFRESH - Duration::from_millis(50);
        assert_eq!(
            peek_due(&mut poll, Some(target()), tick),
            None,
            "the explicit refresh resets the window"
        );
        let due = explicit + REFRESH + Duration::from_millis(1);
        assert_eq!(peek_due(&mut poll, Some(target()), due), Some(target()));
    }

    #[test]
    fn an_unchanged_selection_refreshes_on_the_cadence() {
        let mut poll = PeekPoll::default();
        let first = Instant::now();
        assert_eq!(peek_due(&mut poll, Some(target()), first), None);
        let fetched = first + DEBOUNCE + Duration::from_millis(1);
        assert_eq!(peek_due(&mut poll, Some(target()), fetched), Some(target()));
        let soon = fetched + REFRESH - Duration::from_millis(50);
        assert_eq!(
            peek_due(&mut poll, Some(target()), soon),
            None,
            "no second call inside the refresh window"
        );
        let due = fetched + REFRESH + Duration::from_millis(1);
        assert_eq!(peek_due(&mut poll, Some(target()), due), Some(target()));
    }
}
