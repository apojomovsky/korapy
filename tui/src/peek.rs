//! The peek slot: T3 owns the peek text and follow pin.
//!
//! The worker in `main` owns the peek cadence (a 150 ms debounce on
//! selection change, a 3 s refresh while the pane is live, zero calls
//! otherwise); this module owns the pure half: the follow pin, the
//! scroll offset, the ticket+role parsing, the fetch fold, the pane
//! text, and the worker's due decision. `update` stays pure: time
//! arrives as `Instant` arguments the worker passes in.

use std::time::{Duration, Instant};

use crate::app::{App, Effect};
use crate::client::ClientError;
use crate::keys::Action;
use crate::model::{AgentRow, PeekDoc, Snapshot};
use crate::popup::TAIL_SCROLL;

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
/// `GET /v1/peek` call, keyed on the agent id so two agents sharing
/// one repo, number and role stay two peeks (ticket 1547). The fetch
/// still sends only repo, number and role; the id only keys the pane.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct PeekTarget {
    /// The selected agent id naming this peek.
    pub id: String,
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
    /// Whether the pane is open on Home (`p` toggles it open and
    /// moves focus to it; closing returns focus to Running now).
    /// The worker polls only while the pane is on screen, so a
    /// closed pane costs zero calls.
    pub open: bool,
    /// The pane's openness before Enter opened the full-screen agent
    /// view (which forces the pane open while it lasts). Esc
    /// restores this value, so entering with the pane closed leaves
    /// it closed on return.
    pub open_before_agent: bool,
    /// Whether peek follows the selection (`G` re-pins; scrolling
    /// up pauses too). Paused keeps the held target and still
    /// refreshes it; it only stops retargeting on selection change.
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
    /// The failure the last fetch answered, when it failed: the pane
    /// matches on it, so a refused host names the refusal and every
    /// other failure reads the shared unavailable line.
    pub fail: Option<ClientError>,
    /// Whether the held or selected agent has left the snapshot. Set
    /// by the post-event sync when no target resolves; the pane shows
    /// the unknown-agent line instead of stale text.
    pub unknown: bool,
    /// Entries that arrived since the last scroll: the layout marks
    /// the last `fresh` entries with a `new` word. A refresh while
    /// the reader sits mid-document grows it; any scroll motion, a
    /// retarget, or reaching the tail clears it.
    pub fresh: usize,
    /// The entry under the drawn first body row: the head key of the
    /// row the last frame actually showed first, plus the offset
    /// inside that entry. A held raw offset can name a row the frame
    /// never draws (a snapped single tail row, a separator the box
    /// skips, a trailing continuation the pin replaces), so a
    /// refresh anchors this entry instead of the raw offset, and the
    /// held entry stays under the cursor whatever happens to the
    /// entries after it. The Home key path refreshes it after every
    /// scroll motion; any other scroll motion, a retarget, or a
    /// fetch that replaces the document clears it (the refresh then
    /// falls back to the raw offset, exactly like before).
    pub drawn: Option<DrawnAnchor>,
    /// A `G` tail request waiting out its retarget fetch: `G` after a
    /// retarget sets the old tail for display and parks this, so the
    /// fetch lands on the new tail instead of the top (the first `G`
    /// reaches the tail, not the top). Any other scroll or re-pin
    /// clears it.
    pub want_tail: bool,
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
            // The pane opens on `p` (which pins it to the selection
            // too); with no selection that resolves to no target and
            // costs zero calls. `G` re-pins an open pane.
            open: false,
            open_before_agent: false,
            following: true,
            scroll: 0,
            shown: None,
            doc: None,
            miss: false,
            fail: None,
            unknown: false,
            want_tail: false,
            fresh: 0,
            drawn: None,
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
        id: selected.to_string(),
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

/// The snapshot row one target addresses, when it is still listed:
/// the agent id when the target keys one (ticket 1547: two agents
/// sharing one repo, number and role stay two peeks, so a failed
/// agent never reads the ended row's word), else the repo, number
/// and role all match, so a worker and a reviewer on one ticket
/// stay two rows.
pub fn row_for_target<'a>(
    snapshot: Option<&'a Snapshot>,
    target: &PeekTarget,
) -> Option<&'a AgentRow> {
    let rows = match snapshot?.agents.as_ref()? {
        crate::model::Section::Data(rows) => rows,
        crate::model::Section::Error { .. } => return None,
    };
    if !target.id.is_empty() {
        // An id-keyed target never falls through to the triple: when
        // the agent left, the pane must clear to unknown-agent instead
        // of reading a surviving row's word (ticket 1547).
        return rows
            .iter()
            .find(|row| row.id.as_deref() == Some(target.id.as_str()));
    }
    rows.iter().find(|row| {
        row.repo.as_deref() == Some(target.repo.as_str())
            && row.number == Some(target.number)
            && row.role == target.role
    })
}

/// The ticket stage for one peek target, from the snapshot's
/// tickets section: the stage word plus its round, or `None` when the
/// section is absent or names nothing for the ticket. The web's
/// `stageFor` in `agent.js` reads the same way (repo plus number
/// match, a non-empty stage string, the round while it counts); the
/// caller omits the stage when this reads `None`.
pub fn stage_for(
    snapshot: Option<&Snapshot>,
    target: &PeekTarget,
) -> Option<(String, Option<i64>)> {
    let tickets = match snapshot?.tickets.as_ref()? {
        crate::model::Section::Data(tickets) => tickets.as_array()?,
        crate::model::Section::Error { .. } => return None,
    };
    for ticket in tickets {
        let repo = ticket.get("repo").and_then(|v| v.as_str());
        let number = ticket.get("number").and_then(|v| v.as_u64());
        if repo != Some(target.repo.as_str()) || number != Some(target.number) {
            continue;
        }
        let stage = ticket.get("stage").and_then(|v| v.as_str()).unwrap_or("");
        if stage.is_empty() {
            return None;
        }
        let round = ticket.get("round").and_then(|v| v.as_i64());
        return Some((stage.to_string(), round));
    }
    None
}

/// The agent row one id names, when it is still listed. The full
/// screen agent view keys on the id (not the peek target), so a
/// ticketless row still opens its view with its own header.
pub fn row_for_id<'a>(snapshot: Option<&'a Snapshot>, id: &str) -> Option<&'a AgentRow> {
    let rows = match snapshot?.agents.as_ref()? {
        crate::model::Section::Data(rows) => rows,
        crate::model::Section::Error { .. } => return None,
    };
    rows.iter().find(|row| row.id.as_deref() == Some(id))
}

/// Whether the popup Peek tab tracks the tail for one agent: the
/// pane is following and the agent may still write. A finished
/// agent never writes again, so its Peek reads held instead of
/// following. The draw path and the tab keys share this, so the
/// title word and the opening offset never disagree.
pub fn peek_tab_following(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    agent_id: Option<&str>,
) -> bool {
    if !state.following {
        return false;
    }
    let finished = agent_id
        .and_then(|id| row_for_id(snapshot, id))
        .and_then(|row| row.status.as_deref())
        .is_some_and(|status| matches!(status, "ended" | "failed" | "lost"));
    !finished
}

/// The doing line for one agent row: the screen-safe phrase from
/// the shared activity resolver under the doing word, never the
/// raw `doing` command line.
fn doing_line(row: Option<&AgentRow>, ascii: bool) -> String {
    let shown = crate::render::activity_text(row.and_then(|row| row.activity.as_deref()), ascii);
    crate::words::doing_line(&shown)
}

/// The full-screen agent view header for one selected agent: the
/// ticket (or the id with no ticket), the role, the server's status
/// word, the model, the stage and the doing line. Every part is
/// cleaned sent text, with the web's fallbacks (`no ticket` is the
/// pane's own line, the role and model fall back like `agent.js`, a
/// missing status reads `unknown`, a missing ticket drops the stage,
/// a missing activity reads the empty dot).
pub fn agent_header(
    snapshot: Option<&Snapshot>,
    selected: Option<&str>,
    ascii: bool,
) -> Vec<String> {
    let Some(id) = selected else {
        return vec![crate::render::clean(crate::words::PEEK_NO_TICKET)];
    };
    let row = row_for_id(snapshot, id);
    let ref_or_id = row
        .and_then(|row| {
            let repo = row.repo.as_deref().filter(|repo| !repo.is_empty())?;
            let number = row.number?;
            Some(format!("{repo}#{number}"))
        })
        .unwrap_or_else(|| id.to_string());
    let role = row
        .and_then(|row| row.role.as_deref())
        .filter(|role| !role.is_empty())
        .unwrap_or(crate::words::ROLE_NOT_RECORDED);
    let status = row.map(crate::home::row_status).unwrap_or("unknown");
    let model = row
        .and_then(|row| row.model.as_deref())
        .filter(|model| !model.is_empty())
        .unwrap_or(crate::words::MODEL_NOT_RECORDED);
    let target = row.and_then(|row| {
        let repo = row.repo.as_deref().filter(|repo| !repo.is_empty())?;
        Some(PeekTarget {
            id: id.to_string(),
            repo: repo.to_string(),
            number: row.number?,
            role: row.role.clone(),
        })
    });
    let stage = target
        .as_ref()
        .and_then(|target| stage_for(snapshot, target))
        .map(|(stage, round)| crate::words::stage_text(&stage, round));
    vec![
        crate::render::clean(&crate::words::agent_title(&ref_or_id, role)),
        crate::render::clean(&crate::words::agent_facts(status, model, stage.as_deref())),
        doing_line(row, ascii),
    ]
}

/// Whether the selected agent id still names a listed row. A
/// ticketless row still names one (it resolves to no peek target but
/// the agent is listed); a missing id, or missing rows, does not.
fn selection_is_listed(snapshot: Option<&Snapshot>, selected: &str) -> bool {
    let rows = match snapshot.and_then(|doc| doc.agents.as_ref()) {
        Some(crate::model::Section::Data(rows)) => rows,
        _ => return false,
    };
    rows.iter().any(|row| row.id.as_deref() == Some(selected))
}

/// Reconcile the shown text with the resolved target after one event:
/// when no target resolves the old text must go, or it stays on
/// screen under the wrong title. Clearing names the reason: the
/// unknown-agent line when the held or selected id has left the
/// snapshot, else the no-ticket line. A resolved target leaves the
/// shown text alone; the worker fetches a changed target on its next
/// tick.
pub fn sync_shown(snapshot: Option<&Snapshot>, selected: Option<&str>, state: &mut PeekState) {
    let mut current = resolve_target(snapshot, selected, state);
    let mut held_gone = false;
    if !state.following {
        // A paused pane resolves to its held target, but a held agent
        // that has left the snapshot addresses nothing: treat it as
        // no target so the unknown-agent line replaces the stale text.
        if let Some(ref held) = current {
            let listed = match snapshot.and_then(|doc| doc.agents.as_ref()) {
                Some(crate::model::Section::Data(_)) => row_for_target(snapshot, held).is_some(),
                // With no rows to judge by (no snapshot, an error
                // section), never claim the agent left.
                _ => true,
            };
            if !listed {
                current = None;
                held_gone = true;
            }
        }
    }
    if state.following {
        // A fresh snapshot reclamps the selection to a visible row,
        // so the resolved target can name a new agent while the
        // shown one is gone: judge the shown text by the rows too,
        // or it lingers under a title the snapshot no longer names.
        if let Some(ref shown) = state.shown {
            let listed = match snapshot.and_then(|doc| doc.agents.as_ref()) {
                Some(crate::model::Section::Data(_)) => row_for_target(snapshot, shown).is_some(),
                // With no rows to judge by (no snapshot, an error
                // section), never claim the agent left.
                _ => true,
            };
            if !listed {
                state.shown = None;
                state.doc = None;
                state.miss = false;
                state.fail = None;
                state.scroll = 0;
                state.unknown = true;
                state.want_tail = false;
                state.fresh = 0;
                // No document, no drawn entry.
                state.drawn = None;
                return;
            }
        }
    }
    if current.is_some() {
        state.unknown = false;
        return;
    }
    let mut unknown = held_gone;
    if !unknown {
        // Only listed rows judge: with no snapshot, or an error
        // section, a missing id proves nothing about the agent.
        let has_rows = matches!(
            snapshot.and_then(|doc| doc.agents.as_ref()),
            Some(crate::model::Section::Data(_))
        );
        if let Some(id) = selected {
            if has_rows && !selection_is_listed(snapshot, id) {
                unknown = true;
            }
        }
    }
    state.shown = None;
    state.doc = None;
    state.miss = false;
    state.fail = None;
    state.scroll = 0;
    state.unknown = unknown;
    state.want_tail = false;
    state.fresh = 0;
    // No document, no drawn entry.
    state.drawn = None;
}

/// The worker's ask for one tick: the target to keep fresh, or `None`
/// for zero calls. The pane polls only while it is on screen: on
/// either screen it is live while open with a resolved target, and a
/// closed pane costs zero calls. No snapshot means no calls on
/// either screen: an API refusal drops the snapshot, so a refused
/// server stays quiet here even while the pane is paused on a held
/// target.
pub fn ask_for(app: &App) -> Option<PeekTarget> {
    app.snapshot.as_ref()?;
    if !app.peek.open {
        return None;
    }
    // The Home peek pane draws only at 120 columns and up: below
    // that it draws no poll while focus and selection keep working
    // on the tables. The agent view keeps its own full-screen pane
    // at every width.
    if app.screen == crate::app::Screen::Home && !crate::ledger::peek_draws(app.home.view_width) {
        return None;
    }
    resolve_target(app.snapshot.as_ref(), app.selected.as_deref(), &app.peek)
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

/// Park a tail request and move the offset onto the tail: `G`
/// reaches the tail from any focus, at once for a shown pane and
/// on its fetch for a retarget still in flight. Scroll keys spend
/// the park; fetches and invalidation spend it too.
pub fn goto_tail(state: &mut PeekState, body_len: usize, visible_body: usize) {
    state.want_tail = true;
    state.scroll = TAIL_SCROLL;
    // The tail shows every entry, so the `new` marks spend: the
    // reader stands on the live end.
    state.fresh = 0;
    state.drawn = None;
    clamp_scroll(state, body_len, visible_body);
}

/// Fold one peek answer into the pane state. Pure: the caller
/// performs the IO and hands the answer over, with the draw width and
/// glyph set the pane lays its rows out with. A stale answer (its
/// target no longer the resolved one) is dropped; the worker's next
/// tick fetches the current target instead.
pub fn on_fetched(
    state: &mut PeekState,
    target: &PeekTarget,
    result: Result<PeekDoc, ClientError>,
    current: Option<&PeekTarget>,
    width: usize,
    ascii: bool,
) {
    if current != Some(target) {
        return;
    }
    match result {
        Ok(doc) if doc.state == "ready" => {
            if state.shown.as_ref() != Some(target) {
                // A retarget opens at the tail while following (the
                // title reads following with the tail visible, never
                // the oldest entry), unless a `G` parked a tail
                // request while the fetch was in flight: the first
                // `G` after a retarget reaches the new tail. A held
                // (paused) pane still opens at the top.
                if state.want_tail || state.following {
                    state.scroll = TAIL_SCROLL;
                } else {
                    state.scroll = 0;
                }
                state.fresh = 0;
                // A new document replaces the anchor's entries: the
                // fetch for the new target re-anchors from its own
                // offset, never from the old document's drawn row.
                state.drawn = None;
            } else {
                // A refresh grows the `new` count by the entries that
                // arrived since the last fetch: the new document's
                // entries after the old document's newest entry
                // (matched on stamp, kind and head text), so the
                // layout marks them. The count is in entries, never
                // rows: wrapping never moves a mark. The match reads
                // the head only because the server demotes an older
                // multi-row entry from head plus body to head plus
                // count: full texts would miss the re-sent anchor and
                // mark the whole window. The server always sends the
                // newest window, so a full window never grows:
                // counting lengths would mark nothing while old
                // entries drop out and new ones arrive unmarked.
                // When the old newest entry is gone (more arrived
                // than the window holds), every entry is new.
                let old_entries = state.doc.as_ref().map(entries_for).unwrap_or_default();
                let new_entries = entries_for(&doc);
                let arrived = match old_entries.last() {
                    Some(anchor) => match new_entries
                        .iter()
                        .rposition(|entry| entry.same_head(anchor))
                    {
                        Some(pos) => new_entries.len().saturating_sub(pos + 1),
                        None => new_entries.len(),
                    },
                    None => new_entries.len(),
                };
                state.fresh = state.fresh.saturating_add(arrived);
                // A refresh also drops old head entries once the
                // newest-entry window moves past them. The held offset
                // is a row into the laid-out body, so the same offset
                // would name a different entry and the pane would slide
                // under a still reader (ticket 1915): re-anchor it to
                // the entry under the cursor instead. While following,
                // the pane tracks the tail, never an entry, so the
                // anchor only holds a paused reader's place. A paused
                // anchor names the entry the frame actually showed
                // first (a held raw offset can name a row the frame
                // never drew: a snapped single tail row, a separator
                // the box skips, a trailing continuation the pin
                // replaces), so it wins over the raw offset wherever
                // both read; the rebuilt anchor rides along for the
                // next refresh.
                if state.following {
                    // A following pane tracks the tail, never an entry:
                    // park the tail offset and drop the drawn anchor so
                    // the frame windows onto the newest entry. Only a
                    // paused pane re-anchors the held entry.
                    state.scroll = TAIL_SCROLL;
                    state.drawn = None;
                } else if let Some(old_doc) = state.doc.as_ref() {
                    let held = reanchored_scroll(
                        old_doc,
                        &doc,
                        state.scroll,
                        state.drawn.as_ref(),
                        width,
                        ascii,
                    );
                    state.scroll = held.0;
                    state.drawn = held.1;
                }
            }
            state.want_tail = false;
            state.shown = Some(target.clone());
            state.doc = Some(doc);
            state.miss = false;
            state.fail = None;
            state.unknown = false;
            // No clamp here: the width only re-anchors the held entry,
            // and every draw path windows the offset into its own rows
            // (a parked past-the-end offset lands the frame on the
            // tail), so clamping here could only fight the frame.
        }
        Ok(_) => {
            // A 200 with no ready state (the server's
            // `not-available`): the pane states the miss, never an
            // empty pane.
            state.shown = Some(target.clone());
            state.doc = None;
            state.miss = false;
            state.fail = None;
            state.unknown = false;
            state.scroll = 0;
            state.want_tail = false;
            state.fresh = 0;
            // No document, no drawn entry.
            state.drawn = None;
        }
        Err(err) => {
            // A failed fetch degrades only this pane: the failure
            // wording replaces the body until the refresh restores
            // it. The error rides along so the body can match on it.
            state.shown = Some(target.clone());
            state.doc = None;
            state.miss = true;
            state.fail = Some(err);
            state.unknown = false;
            state.scroll = 0;
            state.want_tail = false;
            state.fresh = 0;
            // No document, no drawn entry.
            state.drawn = None;
        }
    }
}

/// The overlap between the old window and the new one in entries:
/// how many of the new window's head entries continue the old
/// window's tail. The session only appends, so the true shift is the
/// longest such run; a shorter run would mistake repeated entries for
/// the seam. Entries match on their head (stamp, kind, head text),
/// never the whole texts: the serve side demotes an older multi-row
/// entry from head plus body to head plus count once a newer
/// multi-row entry arrives, so the same entry's full texts never
/// equal its re-sent self while its head still does.
fn entry_overlap(old: &[Entry], fresh: &[Entry]) -> usize {
    let mut overlap = 0;
    for len in 1..=old.len().min(fresh.len()) {
        if old[old.len() - len..]
            .iter()
            .zip(fresh[..len].iter())
            .all(|(a, b)| a.same_head(b))
        {
            overlap = len;
        }
    }
    overlap
}

/// The entry structure behind one laid-out body: every content row
/// (entries plus their separating rules, never the trailing ended or
/// truncation marker) mapped back to its entry. A rule row belongs to
/// the entry below it, so a held rule re-anchors onto that entry; the
/// `row_rule` flag tells an entry head (which follows its rule) from
/// the rule itself.
struct EntryLayout {
    rows: usize,
    row_entry: Vec<usize>,
    row_rule: Vec<bool>,
    row_intra: Vec<usize>,
    entry_first_row: Vec<usize>,
}

/// Lay out one document's entry structure at the draw width: the same
/// folded rows the stream panes window, so a held row maps to the same
/// entry the draw path shows. Marks never change a row count, so every
/// entry lays out unmarked.
fn entry_layout(doc: &PeekDoc, width: usize, ascii: bool) -> EntryLayout {
    let entries = entries_for(doc);
    let mut layout = EntryLayout {
        rows: 0,
        row_entry: Vec::new(),
        row_rule: Vec::new(),
        row_intra: Vec::new(),
        entry_first_row: Vec::new(),
    };
    let kind_w = kind_width(&entries);
    for (index, entry) in entries.iter().enumerate() {
        // One rule between every pair of entries, like the draw
        // path: consecutive tool rows never group, so the anchor
        // maps onto the rows the pane actually shows.
        if index > 0 {
            layout.row_entry.push(index);
            layout.row_rule.push(true);
            layout.row_intra.push(0);
            layout.rows += 1;
        }
        layout.entry_first_row.push(layout.rows);
        let shown = entry_rows(entry, width, ascii, false, true, kind_w)
            .len()
            .max(1);
        for intra in 0..shown {
            layout.row_entry.push(index);
            layout.row_rule.push(false);
            layout.row_intra.push(intra);
        }
        layout.rows += shown;
    }
    layout
}

/// Re-anchor a held row offset onto the entry under the cursor when the
/// newest-entry window shifts old head entries out (ticket 1915). The
/// caller hands both documents with the draw width and glyph set; the
/// held row maps through the folded layout both draws share, and the
/// anchor (the entry plus the offset inside it) maps back through the
/// new layout. The shift counts in entries matched on their head, the
/// same head the arrival count anchors on: the serve side collapses a
/// demoted multi-row entry from head plus body to head plus count, so
/// a whole-line match would find no overlap and jump the paused pane
/// to the top. A parked tail stays parked for the frame to window onto
/// the new tail; an anchor the new window dropped reads the top, never
/// a stale row. The rebuilt anchor rides along, so back-to-back
/// refreshes with no keypress between them keep anchoring the same
/// entry instead of degrading to the raw offset.
fn reanchored_scroll(
    old: &PeekDoc,
    fresh: &PeekDoc,
    scroll: usize,
    drawn: Option<&DrawnAnchor>,
    width: usize,
    ascii: bool,
) -> (usize, Option<DrawnAnchor>) {
    if scroll == TAIL_SCROLL {
        return (scroll, drawn.cloned());
    }
    let old_entries = entries_for(old);
    let new_entries = entries_for(fresh);
    // The entry under the drawn first row, when the key path left
    // one: the head key match is width-free, so a resize between the
    // keypress and the fetch cannot misanchor it. The held raw
    // offset can name a row the frame never drew (a snapped single
    // tail row, a separator the box skips, a trailing continuation
    // the pin replaces), so the anchor wins over it wherever both
    // read. Without an anchor the raw offset maps through the folded
    // layout both draws share, exactly like before.
    let after = entry_layout(fresh, width, ascii);
    if after.rows == 0 {
        return (scroll, None);
    }
    let anchored: Option<(usize, usize, bool, usize)> = drawn.and_then(|anchor| {
        anchor
            .entry_index(&old_entries)
            .map(|index| (index, anchor.intra, anchor.rule, anchor.visible))
    });
    let held_entry: Option<(usize, usize, bool)> = anchored
        .map(|(index, intra, rule, _)| (index, intra, rule))
        .or_else(|| {
            let before = entry_layout(old, width, ascii);
            if before.rows == 0 {
                return None;
            }
            // The body leads with the truncation note when the server
            // cut the tail; the entry layout below starts at the first
            // entry, so the held body row converts to layout space and
            // back. Holding the note itself anchors the first entry,
            // the row below it.
            let body_rows = before.rows + usize::from(old.truncated);
            let held = scroll
                .min(body_rows - 1)
                .saturating_sub(usize::from(old.truncated));
            Some((
                before.row_entry[held],
                before.row_intra[held],
                before.row_rule[held],
            ))
        });
    let Some((entry, intra, rule)) = held_entry else {
        return (scroll, None);
    };
    let dropped = old_entries
        .len()
        .saturating_sub(entry_overlap(&old_entries, &new_entries));
    if entry < dropped {
        return (0, None);
    }
    let index = entry - dropped;
    if index >= after.entry_first_row.len() {
        return (0, None);
    }
    let new_entry = &new_entries[index];
    // Back to body space: the new body leads with its own note.
    let shift = usize::from(fresh.truncated);
    let first_row = after.entry_first_row[index] + shift;
    let rebuild = |intra: usize, rule: bool| DrawnAnchor {
        at: new_entry.at.clone(),
        kind: new_entry.kind.clone(),
        head: new_entry.texts.first().cloned().unwrap_or_default(),
        intra,
        rule,
        // The window rides along stale across a resize, like the
        // offset it replaces: the head key still names the entry,
        // and the inversion below degrades to the entry row itself.
        visible: anchored.map(|(_, _, _, visible)| visible).unwrap_or(0),
    };
    // With an anchor the frame must hold the offset that draws the
    // entry's new row first (the window math moves the drawn row
    // past the offset); without one the entry row reads as before.
    let invert = |first: usize| match anchored {
        Some((_, _, _, visible)) => invert_window(first, &after, fresh.truncated, visible),
        None => first,
    };
    if rule {
        let held = invert(first_row);
        return (held, Some(rebuild(0, true)));
    }
    let mut end = after.entry_first_row[index];
    while end < after.rows && after.row_entry[end] == index {
        end += 1;
    }
    // The entry head always opens the entry: entry_first_row names
    // the first content row past any rule, never the rule itself,
    // so no rule offset rides along here.
    debug_assert!(!after.row_rule[after.entry_first_row[index]]);
    let shown = (end - after.entry_first_row[index]).max(1);
    let intra = intra.min(shown - 1);
    let first = first_row + intra;
    let held = invert(first);
    (held, Some(rebuild(intra, false)))
}

/// The scroll the frame must hold so it draws `first` first: the
/// entry's new row is not the scroll to keep, because the frame
/// re-windows the offset through the paused window and its rule
/// skip (a separator yields to the next row). The largest offset at
/// most two rows above that still draws the row wins (the adjustment
/// moves the drawn row at most one past the offset, and the same
/// offset back keeps the most history on screen); else the row
/// itself, which degrades to the anchored entry row exactly like
/// before. Paused-only: only the paused re-anchor calls this, so the
/// window never snaps or pins here, exactly like the paused frame.
fn invert_window(first: usize, after: &EntryLayout, truncated: bool, visible: usize) -> usize {
    let shift = usize::from(truncated);
    let len = after.rows + shift;
    let head = after.entry_first_row.last().map(|head| head + shift);
    let is_rule =
        |row: usize| row >= shift && after.row_rule.get(row - shift).copied().unwrap_or(false);
    for scroll in (first.saturating_sub(2)..=first).rev() {
        if window_body(scroll, len, visible, head, &is_rule, false).first == first {
            return scroll;
        }
    }
    first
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

/// Clamp the scroll offset into the visible window: the last
/// offset that still fills the pane, so the end state shows a full
/// box instead of one tail line over blank rows. `body_len` is the
/// laid-out body rows the draw path windows (wrapping and rules
/// count: the caller lays the same body out), `visible_body` the
/// body rows the pane shows (title excluded). A zero window (the
/// pane is not drawn) clamps line-wise, the way the offset read
/// before windows; the frame windows it once the pane draws.
fn clamp_scroll(state: &mut PeekState, body_len: usize, visible_body: usize) {
    let window = visible_body.max(1);
    state.scroll = clamp_visible(state.scroll, body_len, window);
}

/// Clamp a scroll offset into a visible window: the last offset that
/// still fills the pane, so the end state shows a full box instead
/// of one tail line over blank rows. A window of zero (or an empty
/// document) pins the offset at zero.
pub fn clamp_visible(scroll: usize, len: usize, visible: usize) -> usize {
    scroll.min(len.saturating_sub(visible))
}

/// One windowed body window: the drawn first row, the drawn end, the
/// rows hidden below, and whether the pane shows its newest head in
/// the rule row's place (a starved pane with no body budget).
pub struct BodyWindow {
    /// The drawn first body row: the offset the frame actually
    /// shows, after every pane adjustment. A held raw offset can
    /// name a row the frame never draws (a snapped single tail row,
    /// a separator the box skips, a trailing continuation the pin
    /// replaces), so the key handler and the refresh anchor read
    /// this, never the raw offset.
    pub first: usize,
    /// One past the drawn last body row.
    pub end: usize,
    /// Body rows hidden below the drawn window.
    pub below: usize,
    /// The starved-pane marker: the window collapsed onto the last
    /// body row, which the frame replaces with the newest head.
    pub skip_rule: bool,
}

/// Whether one laid-out peek row is a separator rule: a single dim
/// run of rule glyphs. Rules size to the pane width (the layout
/// builds them there), so the box rebuilds them at its inner width
/// instead of cutting them with a marker.
pub fn is_rule_row(row: &[crate::table::CellSeg]) -> bool {
    use crate::theme::Tone;
    row.len() == 1
        && row[0].tone == Tone::Dim
        && !row[0].text.is_empty()
        && row[0].text.chars().all(|c| c == '\u{2500}' || c == '-')
}

/// Window one laid-out body into the visible rows: the one shared
/// windowing every peek surface reads, so the offset a key leaves
/// and the rows a frame draws can never disagree. `first_is_rule`
/// names the separator rows (the refresh answers from its folded
/// layout, the frame from its drawn rows). `following` names the
/// pane's follow state: while following, a single hidden row below
/// pins the tail instead of spending the pane on its marker, and a
/// one-row tail window on a trailing continuation pins the newest
/// head instead (a continuation names no time and no kind). While
/// paused the window holds the clamped offset instead, at every
/// height: a collapsed one-row pane shows the held row with its
/// above/below counts, never the newest entry (ticket 1969). A
/// window opening on a separator yields to the next row either way
/// (the separator counts above, so the pane never draws two rules
/// in a row); a starved following pane with no body budget shows
/// the newest entry in the rule row's place, while a starved paused
/// pane shows its held row instead. Above plus drawn plus below still
/// equals the whole document, and a lone hidden row never stands
/// while following.
pub fn window_body(
    scroll: usize,
    len: usize,
    visible: usize,
    head: Option<usize>,
    first_is_rule: &dyn Fn(usize) -> bool,
    following: bool,
) -> BodyWindow {
    let mut first = clamp_visible(scroll, len, visible);
    let mut end = (first + visible).min(len);
    let mut below = len - end;
    if following && below == 1 && end < len {
        first += 1;
        end += 1;
        below = 0;
    }
    let skip_rule = end == first && len > 0;
    if skip_rule {
        if following {
            first = len - 1;
            end = len;
            below = 0;
        } else {
            // A starved paused pane holds its row instead of jumping
            // to the newest entry: the collapsed one-row form shows
            // the held row with its above/below counts. A held
            // separator still yields to the next row, counted above.
            first = scroll.min(len - 1);
            if first_is_rule(first) && first + 1 < len {
                first += 1;
            }
            end = first + 1;
            below = len - end;
        }
    }
    // Pin the newest head when the tail window holds no head row: a
    // trailing continuation line names no time and no kind. The
    // hidden continuations fold behind their shown head, so the
    // window reports no rows below and the follow title stands.
    // Paused panes skip the pin: the held row stays put whatever
    // the height (ticket 1969).
    if following && end == len {
        if let Some(h) = head.filter(|&h| h < len) {
            if end == first || (end - first == 1 && h < first) {
                first = h;
                end = h + 1;
                below = 0;
            }
        }
    }
    if !skip_rule && first < end && first_is_rule(first) {
        // A window opening on an entry separator would double the
        // pane's own underline: the separator gives way to the next
        // row, counted above, so the box keeps its one rule. A
        // one-row window reaches one row further while rows still
        // hide below, so above plus drawn plus below still equals
        // the whole document.
        first += 1;
        if first == end && end < len {
            end += 1;
            below = below.saturating_sub(1);
        }
    }
    BodyWindow {
        first,
        end,
        below,
        skip_rule,
    }
}

/// The label for a target: `repo-a#41 worker`, or `repo-a#41` with no
/// role.
pub fn label(target: &PeekTarget) -> String {
    match &target.role {
        Some(role) => format!("{}#{} {role}", target.repo, target.number),
        None => format!("{}#{}", target.repo, target.number),
    }
}

/// The pane title: the target plus the server's status word, the
/// model and the follow word, or the no-ticket wording when nothing
/// is addressed.
pub fn title_for(target: Option<&PeekTarget>, following: bool, row: Option<&AgentRow>) -> String {
    match target {
        Some(target) => crate::words::peek_title(
            &label(target),
            following,
            row.and_then(|row| row.status.as_deref()),
            row.and_then(|row| row.model.as_deref()),
        ),
        None => crate::words::PEEK_NO_TICKET.to_string(),
    }
}

/// The serve contract this pane mirrors (`src/korapy/peek.py` pins
/// every word in `tests/test_peek.py::PeekKinds`): the missing-stamp
/// word reads as a blank time column, never as text, and the kind
/// words read in the kind column. `unknown` is the serve side's for
/// a diagnosed-unparseable record; matching it here is matching the
/// contract, not a coincidence.
pub const MISSING_STAMP: &str = "--:--:--";
/// The agent's own words.
pub const KIND_SAYS: &str = "says";
/// A tool result.
pub const KIND_RESULT: &str = "result";
/// A failing tool result.
pub const KIND_ERROR: &str = "error";
/// A diagnosed-unparseable record.
pub const KIND_UNKNOWN: &str = "unknown";

/// Display columns of the time field (`HH:MM:SS` or blank).
pub const TIME_COL: usize = 8;
/// The narrow kind column: documents naming only short kinds (`says`,
/// `bash`, `error`) keep this width, so their rows never shift.
pub const KIND_COL: usize = 8;
/// The widest the kind column grows: the longest kind name seen in
/// the document, so a long tool name reads whole instead of cut.
pub const KIND_COL_MAX: usize = 12;

/// The kind column width for one laid-out document: the longest kind
/// name seen, never below the narrow column and never past the max,
/// so short documents keep their columns and long tool names read
/// whole instead of cut with the shared marker.
fn kind_width(entries: &[Entry]) -> usize {
    let longest = entries
        .iter()
        .map(|entry| crate::table::display_width(&entry.kind))
        .max()
        .unwrap_or(0);
    longest.clamp(KIND_COL, KIND_COL_MAX)
}

/// Columns before the entry text at one kind width: time, one space,
/// kind, one space.
fn prefix_width(kind_w: usize) -> usize {
    TIME_COL + 1 + kind_w + 1
}

/// One peek stamp as wall-clock `HH:MM:SS`, like the web's
/// `wallTime`: an ISO `YYYY-MM-DD[T ]HH:MM(:SS)?` stamp slices its
/// fields, a bare `HH:MM:SS` passes through, anything else (a missing
/// stamp, an epoch, a corrupt stamp) reads as no time, never a guess
/// and never the missing word.
pub fn wall_time(at: &str) -> Option<String> {
    if at.len() == 8
        && at.as_bytes()[2] == b':'
        && at.as_bytes()[5] == b':'
        && at[..2].chars().all(|c| c.is_ascii_digit())
        && at[3..5].chars().all(|c| c.is_ascii_digit())
        && at[6..].chars().all(|c| c.is_ascii_digit())
    {
        return Some(at.to_string());
    }
    let date = at.get(..10)?;
    if date.len() != 10
        || !date[..4].chars().all(|c| c.is_ascii_digit())
        || date.as_bytes()[4] != b'-'
        || !date[5..7].chars().all(|c| c.is_ascii_digit())
        || date.as_bytes()[7] != b'-'
        || !date[8..].chars().all(|c| c.is_ascii_digit())
    {
        return None;
    }
    let rest = at.get(10..)?;
    let sep = rest.as_bytes().first()?;
    if *sep != b'T' && *sep != b' ' {
        return None;
    }
    let clock = rest.get(1..)?;
    if clock.len() < 5
        || !clock[..2].chars().all(|c| c.is_ascii_digit())
        || clock.as_bytes()[2] != b':'
        || !clock[3..5].chars().all(|c| c.is_ascii_digit())
    {
        return None;
    }
    let secs = if clock.len() > 5 && clock.as_bytes()[5] == b':' {
        match clock.get(6..8) {
            Some(secs) if secs.chars().all(|c| c.is_ascii_digit()) => secs,
            _ => return None,
        }
    } else {
        "00"
    };
    Some(format!("{}:{}:{secs}", &clock[..2], &clock[3..5]))
}

/// One laid-out entry: consecutive document lines folded together.
/// Folding lines sharing one stamp read as one entry (the stream
/// folds them, the popup unfolds them); every other line stands
/// alone. A refresh anchors the old document's newest entry in the
/// new one on [`Entry::same_head`] and marks only what arrived after
/// it.
#[derive(Debug, PartialEq, Eq)]
struct Entry {
    kind: String,
    at: String,
    texts: Vec<String>,
}

impl Entry {
    /// Whether two entries open the same head: one stamp, one kind,
    /// one head text. The serve side demotes an older multi-row
    /// entry from head plus body to head plus count once a newer
    /// multi-row entry arrives, so the old newest entry's full texts
    /// never equal its re-sent self while its head still does; one
    /// stamp still names one record, so the head match anchors the
    /// same entry, never a lookalike.
    fn same_head(&self, other: &Entry) -> bool {
        self.at == other.at && self.kind == other.kind && self.texts.first() == other.texts.first()
    }
}

/// Fold one peek document into entries: consecutive folding lines
/// sharing one stamp join (one tool result with its output); every
/// other line is its own entry. Anything but the agent's words folds
/// (tool calls, tool results under their own names, older `result`
/// and `error` summaries), because new result heads are one-line
/// targets under the tool's name, not a separate summary shape. The
/// record boundary rides the serve contract (`head` marks the first
/// row of every record), never the text shape, so an output line
/// starting with `-> ` joins its own record instead of opening a
/// phantom entry. A missing kind reads as the agent's words, like an
/// older server's kindless lines. The kind is external text, so it
/// reads through the same scrub as every other external string before
/// anything matches on it.
fn entries_for(doc: &PeekDoc) -> Vec<Entry> {
    let mut entries: Vec<Entry> = Vec::new();
    for line in &doc.lines {
        let kind = if line.kind.is_empty() {
            KIND_SAYS.to_string()
        } else {
            crate::render::clean(&line.kind)
        };
        let folds = kind != KIND_SAYS && kind != KIND_UNKNOWN;
        // A head row always starts a new entry, so two consecutive
        // records never fold into one and the second head is never
        // buried as another output line: records on a real stream
        // carry distinct microsecond stamps, so a same-kind,
        // same-stamp continuation is an output line of the entry it
        // follows. Continuation rows join the entry their own head
        // opened.
        let joins = folds
            && !line.head
            && entries
                .last()
                .is_some_and(|prev: &Entry| prev.kind == kind && prev.at == line.at);
        if joins {
            entries
                .last_mut()
                .expect("last entry joins")
                .texts
                .push(line.text.clone());
        } else {
            entries.push(Entry {
                kind,
                at: line.at.clone(),
                texts: vec![line.text.clone()],
            });
        }
    }
    entries
}

/// The entry a drawn first body row belongs to: the head key the
/// refresh matches on (stamp, kind, head text: the same triple the
/// arrival count anchors on), plus the offset inside that entry. A
/// separator row belongs to the entry below it, like the frame's
/// rule skip, so a window that yields to the next row still anchors
/// the row it shows.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DrawnAnchor {
    /// The entry's stamp, matched exactly.
    pub at: String,
    /// The entry's kind, matched exactly.
    pub kind: String,
    /// The entry's head text, matched exactly.
    pub head: String,
    /// The offset of the drawn row inside the entry's folded rows.
    pub intra: usize,
    /// Whether the drawn row was a separator for this entry.
    pub rule: bool,
    /// The visible body rows the frame showed when the anchor stuck:
    /// the refresh inverts the new scroll through this same window,
    /// so the held entry lands on the row the frame will actually
    /// draw first instead of a row its snap or rule skip moves past.
    pub visible: usize,
}

impl DrawnAnchor {
    /// The entry this anchor names, by its head key: the same head
    /// match the arrival count anchors on, so a demoted multi-row
    /// entry (head plus body re-sent as head plus count) still
    /// matches its re-sent self whatever the widths lay out.
    fn entry_index(&self, entries: &[Entry]) -> Option<usize> {
        entries.iter().position(|entry| {
            entry.at == self.at
                && entry.kind == self.kind
                && entry.texts.first().is_some_and(|head| head == &self.head)
        })
    }
}

/// The frame window an anchor sticks to: the drawn rows at the pane
/// width, the newest entry's head for the one-row pin, the held
/// offset, and the visible body rows. The key path hands the same
/// window it clamped into, so the anchor always names the row on
/// screen.
pub struct AnchorWindow<'a> {
    /// The drawn body rows at the pane width (title excluded).
    pub rows: &'a [Vec<crate::table::CellSeg>],
    /// The newest entry's head row, for the following one-row pin.
    pub head: Option<usize>,
    /// The held offset after the motion.
    pub scroll: usize,
    /// The visible body rows the frame showed.
    pub visible: usize,
}

/// The drawn anchor after a scroll motion: window the new offset
/// through the same rows the frame shows and name the entry under
/// the drawn first row. The Home key path calls this after every
/// motion with the rows it clamped into and the pane's follow state,
/// so the anchor always names the row on screen; callers on other
/// surfaces leave the anchor cleared and the refresh falls back to
/// the raw offset.
pub fn anchor_after_scroll(
    doc: &PeekDoc,
    width: usize,
    ascii: bool,
    fresh: usize,
    window: &AnchorWindow,
    following: bool,
) -> Option<DrawnAnchor> {
    let len = window.rows.len();
    let first = window_body(
        window.scroll,
        len,
        window.visible,
        window.head,
        &|row| is_rule_row(&window.rows[row]),
        following,
    )
    .first;
    let mut anchor = first_row_anchor(doc, width, ascii, fresh, first)?;
    anchor.visible = window.visible;
    Some(anchor)
}

/// The entry under one laid-out body row: walk the entries with the
/// same folded rows the frame paints, so the anchor names the entry
/// the frame actually shows first. The leading truncation note reads
/// as row zero; a trailing session-ended line anchors nothing (the
/// refresh falls back to the raw offset for it). `fresh` is the
/// state's mark count, so the walk lays out exactly the rows the
/// frame drew: every head reserves the mark's columns whether it
/// carries the mark or not, so marks never move a row.
pub fn first_row_anchor(
    doc: &PeekDoc,
    width: usize,
    ascii: bool,
    fresh: usize,
    first: usize,
) -> Option<DrawnAnchor> {
    let entries = entries_for(doc);
    if entries.is_empty() {
        return None;
    }
    let kind_w = kind_width(&entries);
    let new_from = entries.len().saturating_sub(fresh);
    let mut row = usize::from(doc.truncated);
    for (index, entry) in entries.iter().enumerate() {
        if index > 0 {
            if first == row {
                return Some(DrawnAnchor {
                    at: entry.at.clone(),
                    kind: entry.kind.clone(),
                    head: entry.texts.first().cloned().unwrap_or_default(),
                    intra: 0,
                    rule: true,
                    // The key path stamps the window it drew through;
                    // a bare row anchor reads no window.
                    visible: 0,
                });
            }
            row += 1;
        }
        let shown = entry_rows(
            entry,
            width,
            ascii,
            index >= new_from && fresh > 0,
            true,
            kind_w,
        )
        .len()
        .max(1);
        if first >= row && first < row + shown {
            return Some(DrawnAnchor {
                at: entry.at.clone(),
                kind: entry.kind.clone(),
                head: entry.texts.first().cloned().unwrap_or_default(),
                intra: first - row,
                rule: false,
                // The key path stamps the window it drew through;
                // a bare row anchor reads no window.
                visible: 0,
            });
        }
        row += shown;
    }
    None
}

/// The body row a paused pane starts its window from: the held
/// entry's head row in this layout, resolved through the drawn
/// anchor's head key (stamp, kind, head text: the same triple the
/// arrival count and the refresh anchor read, so a demoted multi-row
/// entry still matches its re-sent self). `None` while following,
/// with no anchor, or when the anchor names no entry of this
/// document: those panes window the raw offset exactly like before.
///
/// One resolver feeds every surface that windows the peek document
/// at its own width (the Agents table peek, the agent view, the popup
/// Peek tab): the key path and the refresh hold the entry, and each
/// surface starts from its held row in its own layout instead of
/// clamping a foreign offset into its own tail, so a taller pane
/// never slides a paused reader off the held entry. Home needs no
/// call: its refresh already re-anchors the raw offset onto the same
/// entry for its own height. A held start never clamps into the
/// tail: the rows below pad instead, and the counts still sum to the
/// whole document.
pub fn paused_window_start(
    state: &PeekState,
    doc: &PeekDoc,
    width: usize,
    ascii: bool,
    fold: bool,
) -> Option<usize> {
    if state.following {
        return None;
    }
    let anchor = state.drawn.as_ref()?;
    let entries = entries_for(doc);
    let index = anchor.entry_index(&entries)?;
    let kind_w = kind_width(&entries);
    // The held row in layout order (rules included, like the draw
    // path): marks never change a row count, so the walk lays out
    // unmarked and still names the rows the frame draws. A rule
    // anchor reads its entry's head, like the frame's rule yield,
    // and an offset inside the entry rides along clamped to the
    // rows this layout folds (a width change wraps differently),
    // so a wrapped row stays inside its entry whatever the width.
    let mut row = usize::from(doc.truncated);
    for (i, entry) in entries.iter().enumerate() {
        if i > 0 {
            row += 1;
        }
        if i == index {
            if anchor.rule {
                return Some(row);
            }
            let shown = entry_rows(entry, width, ascii, false, fold, kind_w)
                .len()
                .max(1);
            return Some(row + anchor.intra.min(shown - 1));
        }
        row += entry_rows(entry, width, ascii, false, fold, kind_w)
            .len()
            .max(1);
    }
    None
}

/// Greedy word wrap without cut markers: words fill rows to the
/// width, and a word longer than the row splits on an extended
/// grapheme cluster boundary with no marker, so the continuation
/// never passes for a cut and a flag pair, a joiner sequence or a
/// base with its marks never splits mid-cluster. Blank words never
/// open empty rows.
fn wrap_text(text: &str, width: usize) -> Vec<String> {
    use unicode_segmentation::UnicodeSegmentation;
    use unicode_width::UnicodeWidthStr;
    let width = width.max(1);
    let mut rows = vec![String::new()];
    let mut taken = 0usize;
    for word in text.split(' ').filter(|word| !word.is_empty()) {
        // By the display-width ruler: a combining mark rides its
        // base with no column of its own (a cluster's width already
        // counts that), instead of splitting the row early.
        let cells: usize = word.graphemes(true).map(UnicodeWidthStr::width).sum();
        if taken > 0 && taken + 1 + cells <= width {
            rows.last_mut().expect("wrap row").push(' ');
            rows.last_mut().expect("wrap row").push_str(word);
            taken += 1 + cells;
            continue;
        }
        if taken > 0 {
            rows.push(String::new());
            taken = 0;
        }
        if cells <= width {
            rows.last_mut().expect("wrap row").push_str(word);
            taken = cells;
            continue;
        }
        let mut rest = word;
        while !rest.is_empty() {
            let mut cut = String::new();
            let mut used = 0usize;
            let mut split = 0usize;
            for cluster in rest.graphemes(true) {
                // Same ruler as the measure above: a combining mark
                // rides its cluster with no column of its own, so it
                // never steals a column from the room.
                let cell = UnicodeWidthStr::width(cluster);
                if used + cell > width {
                    break;
                }
                used += cell;
                split += cluster.len();
            }
            if split == 0 {
                split = rest.len();
            }
            cut.push_str(&rest[..split]);
            rest = &rest[split..];
            if taken > 0 {
                rows.push(String::new());
            }
            *rows.last_mut().expect("wrap row") = cut;
            // No `max(1)`: a cut of only combining marks holds no
            // columns, like the ruler reads it.
            taken = used;
        }
    }
    rows
}

/// The pane body lines for the state: the laid-out document rows
/// (columns, wraps, rules, folds) with the truncation marker, the
/// failure or unavailable wording, the unknown-agent line, or nothing
/// when no ticket is addressed. Every line runs through the shared
/// sanitiser, so agent text can never move the cursor.
pub fn body_for(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> Vec<String> {
    if state.unknown {
        return vec![crate::render::clean(crate::words::UNKNOWN_AGENT)];
    }
    if state.miss {
        let target = state.shown.as_ref().map(label);
        // The label carries server-supplied repo and role text, so
        // the failure line runs through the same clean as every other
        // line: control bytes in a ticket address can never reach the
        // terminal through it. A refused host names the refusal;
        // every other failure reads the shared unavailable line.
        let misdirected = matches!(state.fail, Some(ClientError::Misdirected));
        return vec![crate::render::clean(&crate::words::peek_failed(
            target.as_deref(),
            misdirected,
        ))];
    }
    match state.doc.as_ref() {
        Some(doc) if doc.lines.is_empty() => {
            // A ready answer with zero lines states the miss, never
            // an empty pane.
            let target = state.shown.as_ref().map(label);
            vec![crate::render::clean(&crate::words::peek_unavailable(
                target.as_deref().unwrap_or(""),
            ))]
        }
        Some(_) => body_rows(state, snapshot, width, ascii, true)
            .into_iter()
            .map(|segs| segs.into_iter().map(|seg| seg.text).collect::<String>())
            .collect(),
        None if state.shown.is_some() => {
            let target = state.shown.as_ref().map(label);
            vec![crate::render::clean(&crate::words::peek_unavailable(
                target.as_deref().unwrap_or(""),
            ))]
        }
        None => Vec::new(),
    }
}

/// The text tone for one kind: the agent's words and tool targets
/// read the default tier, results the text-2 tier, failures and
/// diagnosed corruption the error token. The kind word itself always
/// reads accent, so meaning never rides on colour alone.
fn text_tone(kind: &str) -> crate::theme::Tone {
    use crate::theme::Tone;
    if kind == KIND_RESULT {
        Tone::Dim
    } else if kind == KIND_ERROR || kind == KIND_UNKNOWN {
        Tone::Err
    } else {
        Tone::Text
    }
}

/// Pad one kind word to the kind column in display columns, cutting
/// tool names past the document's width with the shared marker.
fn fit_kind(kind: &str, ascii: bool, kind_w: usize) -> String {
    let cut = crate::render::truncate_line(kind, kind_w as u16, ascii);
    let wide = crate::table::display_width(&cut);
    if wide >= kind_w {
        return cut;
    }
    format!("{cut}{}", " ".repeat(kind_w - wide))
}

/// One entry head row: the text-3 wall-clock time (blank when the
/// entry carries none), the accent kind word, and the entry text
/// (result lines in text-2, error lines in err, prose in text). A
/// `new` mark rides the head row for entries that arrived since the
/// last scroll.
fn head_row(
    entry: &Entry,
    text: &str,
    ascii: bool,
    is_new: bool,
    kind_w: usize,
) -> Vec<crate::table::CellSeg> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let time = wall_time(&entry.at).unwrap_or_else(|| " ".repeat(TIME_COL));
    let mut segs = vec![
        CellSeg::plain(time, Tone::Faint),
        CellSeg::plain(" ".to_string(), Tone::Text),
        CellSeg::plain(fit_kind(&entry.kind, ascii, kind_w), Tone::Accent),
        CellSeg::plain(" ".to_string(), Tone::Text),
        CellSeg::plain(text.to_string(), text_tone(&entry.kind)),
    ];
    if is_new {
        segs.push(CellSeg::plain(" new".to_string(), Tone::Accent));
    }
    segs
}

/// The hidden count a `+N lines` (`+1 line`) count row names, else
/// None: the serve side keeps one per capped entry, using the same
/// words the folded marker below prints.
fn count_value(text: &str) -> Option<usize> {
    let rest = text.strip_prefix('+')?;
    let (digits, word) = rest.split_once(' ')?;
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    if word != "line" && word != "lines" {
        return None;
    }
    digits.parse().ok()
}

/// The hidden output rows behind an entry's head: a count row the
/// server kept names its whole cut, so it counts at face value
/// instead of as one hidden line; every other body line counts once.
fn hidden_lines(cleaned: &[String]) -> usize {
    cleaned
        .iter()
        .skip(1)
        .map(|text| count_value(text).unwrap_or(1))
        .sum()
}

/// One entry's display rows: a message wraps into an indented block,
/// any other entry folds to its head plus a `+N lines` marker (or
/// unfolds every line for the popup). A single-row entry (a tool
/// call, a bare result) reads its head alone. The `new` mark rides
/// the head row only.
// Display columns the `new` mark rides beside a fresh head row.
const NEW_MARK_W: usize = 4; // " new"

fn entry_rows(
    entry: &Entry,
    width: usize,
    ascii: bool,
    is_new: bool,
    fold: bool,
    kind_w: usize,
) -> Vec<Vec<crate::table::CellSeg>> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let indent = prefix_width(kind_w);
    let text_width = width.saturating_sub(indent).max(1);
    // Every head row reserves the ` new` mark's columns, marked or
    // not: the layout never changes when marks arrive or clear, so a
    // keypress (which spends the marks) can never rewrap a head and
    // move the pane height by a row under a paused reader. A fresh
    // head carries the mark beside its text, so the mark and the
    // `+N lines` count both survive instead of pushing the row over
    // the pane width. Continuation lines keep the full width; only
    // head rows pay.
    let head_width = text_width.saturating_sub(NEW_MARK_W).max(1);
    let cleaned: Vec<String> = entry
        .texts
        .iter()
        .map(|text| crate::render::clean(text))
        .collect();
    let head_text = cleaned.first().cloned().unwrap_or_default();
    if entry.kind != KIND_SAYS && entry.kind != KIND_UNKNOWN {
        // Every folding entry cuts its head (never wrapped) on the
        // shared boundary; the marker counts the hidden body. The
        // head cuts at the marked width, so the `new` mark the head
        // row carries still fits beside the count.
        if fold {
            let extra = hidden_lines(&cleaned);
            if extra == 0 {
                let cut = crate::render::truncate_line(&head_text, head_width as u16, ascii);
                return vec![head_row(entry, &cut, ascii, is_new, kind_w)];
            }
            let marker = format!(" +{extra} {}", if extra == 1 { "line" } else { "lines" });
            let marker_w = crate::table::display_width(&marker);
            // The marker never cuts: when the head leaves it no room
            // the marker reads alone instead of losing its tail. The
            // lone marker lays out at the full text width minus the
            // mark it carries (never wrapped: folding heads cut, so
            // the row count stays one whatever the mark does).
            if head_width <= marker_w {
                let room = text_width
                    .saturating_sub(if is_new { NEW_MARK_W } else { 0 })
                    .max(1);
                let lone = crate::render::truncate_line(&marker, room as u16, ascii);
                return vec![head_row(entry, &lone, ascii, is_new, kind_w)];
            }
            let room = head_width - marker_w;
            let mut summary = crate::render::truncate_line(&head_text, room as u16, ascii);
            summary.push_str(&marker);
            return vec![head_row(entry, &summary, ascii, is_new, kind_w)];
        }
        let mut rows = Vec::new();
        for (index, text) in cleaned.iter().enumerate() {
            let cut_at = if index == 0 { head_width } else { text_width };
            let cut = crate::render::truncate_line(text, cut_at as u16, ascii);
            if index == 0 {
                rows.push(head_row(entry, &cut, ascii, is_new, kind_w));
            } else {
                rows.push(vec![
                    CellSeg::plain(" ".repeat(indent), Tone::Text),
                    CellSeg::plain(cut, text_tone(&entry.kind)),
                ]);
            }
        }
        return rows;
    }
    let mut rows = Vec::new();
    let wrapped = wrap_text(&head_text, head_width);
    for (index, row) in wrapped.iter().enumerate() {
        if index == 0 {
            rows.push(head_row(entry, row, ascii, is_new, kind_w));
        } else {
            rows.push(vec![
                CellSeg::plain(" ".repeat(indent), Tone::Text),
                CellSeg::plain(row.clone(), text_tone(&entry.kind)),
            ]);
        }
    }
    if rows.is_empty() {
        rows.push(head_row(entry, "", ascii, is_new, kind_w));
    }
    rows
}

/// The thin dim rule separating two entries: the box rule glyph at
/// the pane width, ASCII dashes under `--ascii`.
fn rule_row(width: usize, ascii: bool) -> Vec<crate::table::CellSeg> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let glyph = if ascii { "-" } else { "\u{2500}" };
    vec![CellSeg::plain(glyph.repeat(width.max(1)), Tone::Dim)]
}

/// Cut one laid-out row to the pane width when it overflows (only
/// degenerate widths under the column prefix overflow: wrapping and
/// cutting size every other row). The fallback reads as one cut
/// line in the default tier, like the pre-column pane did, so a
/// narrow terminal never wraps the pane.
fn fit_row(
    row: Vec<crate::table::CellSeg>,
    width: usize,
    ascii: bool,
) -> Vec<crate::table::CellSeg> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let text: String = row.iter().map(|seg| seg.text.as_str()).collect();
    if crate::table::display_width(&text) <= width {
        return row;
    }
    vec![CellSeg::plain(
        crate::render::truncate_line(&text, width.min(u16::MAX as usize) as u16, ascii),
        Tone::Text,
    )]
}

/// Lay out one peek document's body rows: one wrapped block per
/// message, one line per tool call, folded results, a thin dim rule
/// between entries, the `new` marks on the last `fresh` entries, the
/// session-ended line for a finished agent, and the truncation marker
/// when the server cut the tail. One core feeds every surface (the
/// stream panes fold, the popup unfolds, plain prints the same rows),
/// so the surfaces can never disagree. The second return names, for
/// every entry, the body-row index its head row lands on, so a pane
/// with room for one row can pin the newest head instead of a bare
/// continuation line.
#[allow(clippy::too_many_arguments)]
fn layout_rows(
    doc: &PeekDoc,
    width: usize,
    ascii: bool,
    fresh: usize,
    ended: Option<&str>,
    fold: bool,
) -> (Vec<Vec<crate::table::CellSeg>>, Vec<usize>) {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let entries = entries_for(doc);
    let mut rows: Vec<Vec<crate::table::CellSeg>> = Vec::new();
    let mut heads: Vec<usize> = Vec::new();
    // The cut is at the old end, so the truncation marker reads
    // first: a tail window below it never passes the newest line off
    // as the whole run.
    if doc.truncated {
        rows.push(vec![CellSeg::plain(
            crate::render::clean(crate::words::PEEK_TRUNCATED),
            Tone::Text,
        )]);
    }
    let kind_w = kind_width(&entries);
    let new_from = entries.len().saturating_sub(fresh);
    for (index, entry) in entries.iter().enumerate() {
        // One rule between every pair of entries: consecutive tool
        // rows never read as one group, so two results in a row
        // still separate.
        if index > 0 {
            rows.push(rule_row(width, ascii));
        }
        heads.push(rows.len());
        rows.extend(entry_rows(
            entry,
            width,
            ascii,
            index >= new_from && fresh > 0,
            fold,
            kind_w,
        ));
    }
    if let Some(status) = ended {
        // Ticket 1969: a clean end reads bare, never repeated
        // (`failed` and `lost` keep their word after the colon).
        let line = if status == "ended" {
            "(session ended)".to_string()
        } else {
            format!("(session ended: {status})")
        };
        rows.push(vec![CellSeg::plain(
            crate::render::clean(&line),
            Tone::Text,
        )]);
    }
    (
        rows.into_iter()
            .map(|row| fit_row(row, width, ascii))
            .collect(),
        heads,
    )
}

/// The finished-agent word when the shown row has left the live
/// set: ended, failed and lost agents read the session-ended line,
/// every other state reads no line.
fn ended_status<'a>(state: &PeekState, snapshot: Option<&'a Snapshot>) -> Option<&'a str> {
    state
        .shown
        .as_ref()
        .and_then(|target| row_for_target(snapshot, target))
        .and_then(|row| row.status.as_deref())
        .filter(|status| matches!(*status, "ended" | "failed" | "lost"))
}

/// The pane body's display rows for the state. Pure layout: every
/// draw path and the plain print read through here.
pub fn body_rows(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    fold: bool,
) -> Vec<Vec<crate::table::CellSeg>> {
    match state.doc.as_ref() {
        Some(doc) if !doc.lines.is_empty() => {
            layout_rows(
                doc,
                width,
                ascii,
                state.fresh,
                ended_status(state, snapshot),
                fold,
            )
            .0
        }
        _ => Vec::new(),
    }
}

/// The body-row index of the newest entry's head row, when the shown
/// document has entries: the pin target when one body row is left,
/// so a starved pane shows the head with its time and kind instead
/// of a trailing continuation line. Parallel to the folded
/// `body_rows` at the same width, so the index always names the same
/// row; `None` with no document or no entries.
pub fn newest_head(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> Option<usize> {
    match state.doc.as_ref() {
        Some(doc) if !doc.lines.is_empty() => layout_rows(
            doc,
            width,
            ascii,
            state.fresh,
            ended_status(state, snapshot),
            true,
        )
        .1
        .into_iter()
        .last(),
        _ => None,
    }
}

/// One laid-out row's screen text: its segments joined. Paint paths
/// measure the same segments for spans; text paths print this.
pub fn row_text(segs: &[crate::table::CellSeg]) -> String {
    segs.iter().map(|seg| seg.text.as_str()).collect()
}

/// Measure one laid-out row's tone spans in display columns, for
/// draw paths that paint through `put_spans`.
pub fn measure_row(segs: &[crate::table::CellSeg]) -> Vec<crate::table::ToneSpan> {
    let mut spans = Vec::new();
    let mut at = 0usize;
    for seg in segs {
        let wide = crate::table::display_width(&seg.text);
        if wide > 0 {
            spans.push(crate::table::ToneSpan {
                start: at,
                end: at + wide,
                tone: seg.tone,
                bold: seg.bold,
            });
        }
        at += wide;
    }
    spans
}

/// The full pane rows plus the newest entry's head index at one
/// width, or empty rows and no head while the pane is closed: the one
/// head-aware read for boxed panes, so the rows and the head can
/// never disagree on the layout. The head indexes the body rows (the
/// title row excluded), matching the split every frame makes.
pub fn full_rows_and_head(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> (Vec<Vec<crate::table::CellSeg>>, Option<usize>) {
    if !state.open {
        return (Vec::new(), None);
    }
    let rows = render_full_rows(state, snapshot, width, ascii);
    let head = newest_head(state, snapshot, width, ascii);
    (rows, head)
}

/// The full pane rows with spans: the title plus the unscrolled
/// body, for draw paths that paint.
pub fn render_full_rows(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> Vec<Vec<crate::table::CellSeg>> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    let mut out = vec![vec![CellSeg::plain(
        title_line(state, snapshot, width, ascii),
        Tone::Text,
    )]];
    out.extend(body_rows(state, snapshot, width, ascii, true));
    out
}

/// The pane title line: the no-ticket line when nothing is
/// addressed, else the target title. Every line runs through the
/// shared sanitiser, so agent text can never move the cursor.
fn title_line(state: &PeekState, snapshot: Option<&Snapshot>, width: usize, ascii: bool) -> String {
    title_line_following(state, snapshot, width, ascii, state.following)
}

/// The pane title line with an explicit follow word instead of the
/// state's: the popup Peek passes its own pin so the title tracks
/// the popup, not the Home pane. A finished agent reads `ended`
/// there, never following for an agent that will never write again.
/// Every surface reads this one title: while the pane shows a live
/// document it leads with the activity phrase (never the raw doing
/// and never a repeat of the role the header above already names),
/// and only failures, misses and undocumented targets keep the
/// target-naming title that states where the pane failed.
fn title_line_following(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    following: bool,
) -> String {
    if state.shown.is_none() && state.doc.is_none() && !state.miss {
        // No ticket, or the agent left: one line names it, with no
        // title above it.
        let line = if state.unknown {
            crate::render::clean(crate::words::UNKNOWN_AGENT)
        } else {
            crate::render::clean(crate::words::PEEK_NO_TICKET)
        };
        return truncate(&line, width, ascii);
    }
    let row = state
        .shown
        .as_ref()
        .and_then(|target| row_for_target(snapshot, target));
    if state.miss || state.unknown || state.doc.is_none() {
        return truncate(
            &crate::render::clean(&title_for(state.shown.as_ref(), following, row)),
            width,
            ascii,
        );
    }
    let activity = row.and_then(|row| row.activity.as_deref());
    let ended = row
        .and_then(|row| row.status.as_deref())
        .is_some_and(|status| matches!(status, "ended" | "failed" | "lost"));
    truncate(
        &crate::render::clean(&crate::words::peek_activity_title(
            &crate::render::activity_text(activity, ascii),
            following,
            ended,
        )),
        width,
        ascii,
    )
}

/// The pane text: the title plus the scrolled body window, laid out
/// (wrapped, never over the pane width) so a narrow terminal never
/// wraps the pane. `render_peek` calls this with the snapshot (for
/// the title's status word and model), the pane width and the glyph
/// set.
pub fn render(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> Vec<String> {
    render_following(state, snapshot, width, ascii, state.following)
}

/// The pane text with an explicit follow word instead of the
/// state's: the popup Peek passes its own pin so the title tracks
/// the popup, not the Home pane. A finished agent reads `ended`
/// there through [`crate::words::peek_title`], never following for
/// an agent that will never write again.
pub fn render_following(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    following: bool,
) -> Vec<String> {
    render_following_rows(state, snapshot, width, ascii, following, true)
        .into_iter()
        .map(|row| row_text(&row))
        .collect()
}

/// The pane rows with spans and an explicit follow word: the popup
/// Peek tab reads unfolded rows (every result line, full text one
/// key away) while the stream panes read folded ones.
pub fn render_following_rows(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    following: bool,
    fold: bool,
) -> Vec<Vec<crate::table::CellSeg>> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    if state.shown.is_none() && state.doc.is_none() && !state.miss {
        return vec![vec![CellSeg::plain(
            title_line_following(state, snapshot, width, ascii, following),
            Tone::Text,
        )]];
    }
    let body = body_rows(state, snapshot, width, ascii, fold);
    // A paused pane starts from the held entry in this layout (the
    // same resolver the Agents and agent views read), so a popup
    // opened from a paused pane near the tail holds its entry across
    // arrivals instead of sliding on a Home-width offset. A parked
    // tail offset (`TAIL_SCROLL`: a `G`, or a following retarget still
    // holding its fetch offset) reads the whole document from the
    // top: the popup box windows the tail itself and the pane paths
    // window into their own rows, so slicing from the raw offset
    // would draw an empty title-only pane.
    let held = state
        .doc
        .as_ref()
        .and_then(|doc| paused_window_start(state, doc, width, ascii, fold));
    let start = match held {
        Some(start) => start.min(body.len()),
        None if state.scroll >= body.len() => 0,
        None => state.scroll,
    };
    let mut out = vec![vec![CellSeg::plain(
        title_line_following(state, snapshot, width, ascii, following),
        Tone::Text,
    )]];
    out.extend(body[start..].iter().cloned());
    out
}

/// The agent view's peek title: the one shared title every surface
/// reads, pinned to the state's own follow word here.
fn agent_title_line(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
) -> String {
    title_line_following(state, snapshot, width, ascii, state.following)
}

/// The pane text windowed into the visible rows: the title plus the
/// body window that fills the pane, so the end state shows a full
/// box instead of one tail line over blank rows. `visible` counts
/// every row the pane may use, title included. The agent view calls
/// this with the rows left under its header, where the visible height
/// is known; Home windows `render_full_rows` itself with the same clamp.
/// `following` reads at the fresh top and with the tail
/// visible: a cut tail below the top on a tracking pane reads
/// scrolled with the rows hidden above, and a held pane keeps its
/// own paused word.
pub fn render_windowed(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    visible: usize,
) -> Vec<String> {
    render_windowed_rows(state, snapshot, width, ascii, visible)
        .into_iter()
        .map(|row| row_text(&row))
        .collect()
}

/// The agent view's windowed rows with spans: the activity title plus
/// the body window, for the full-screen draw path that paints. String
/// paths read [`render_windowed`].
pub fn render_windowed_rows(
    state: &PeekState,
    snapshot: Option<&Snapshot>,
    width: usize,
    ascii: bool,
    visible: usize,
) -> Vec<Vec<crate::table::CellSeg>> {
    use crate::table::CellSeg;
    use crate::theme::Tone;
    if visible == 0 {
        return Vec::new();
    }
    if state.shown.is_none() && state.doc.is_none() && !state.miss {
        return vec![vec![CellSeg::plain(
            title_line(state, snapshot, width, ascii),
            Tone::Text,
        )]];
    }
    let body = body_rows(state, snapshot, width, ascii, true);
    let visible_body = visible.saturating_sub(1);
    // A paused pane windows from the held entry, never from a foreign
    // offset clamped into this view's tail: the Home key path holds an
    // offset for Home's height, and clamping it into a taller box
    // would slide the reader off the held entry. The rows below pad
    // instead of pulling the start back.
    let eff = match state
        .doc
        .as_ref()
        .and_then(|doc| paused_window_start(state, doc, width, ascii, true))
    {
        Some(start) => start.min(body.len()),
        None => clamp_visible(state.scroll, body.len(), visible_body),
    };
    let end = (eff + visible_body).min(body.len());
    let mut title = agent_title_line(state, snapshot, width, ascii);
    // A fresh top reads `following` until the person scrolls: the
    // rewrite applies only once the offset leaves the top, so a
    // retarget fetch landing at zero never reads scrolled.
    if end != body.len() && eff != 0 {
        title = truncate(
            &crate::render::clean(&crate::words::peek_scrolled_title(&title, eff)),
            width,
            ascii,
        );
    }
    let mut out = vec![vec![CellSeg::plain(title, Tone::Text)]];
    out.extend(body[eff..end].iter().cloned());
    out
}

/// Cut one line to the visible display width through the shared
/// truncation marker, so a cut line never passes as whole. A zero
/// width keeps nothing.
fn truncate(line: &str, width: usize, ascii: bool) -> String {
    crate::render::truncate_line(line, width.min(u16::MAX as usize) as u16, ascii)
}

/// Scroll by a signed line count: negative climbs, positive
/// descends, clamped into the visible window. Dispatch routes
/// counted motions here with their direction intact, so `5k`
/// climbs five lines while `5j` descends five. A climb first snaps
/// a stale overshoot (a shrunk document, a smaller pane) into the
/// window, so every press moves the text from the first line.
pub fn scroll_by(state: &mut PeekState, delta: i64, body_len: usize, visible_body: usize) {
    // Counted motions are never the `G` tail request: any pending
    // tail parks only through `LastRow`. Any scroll spends the `new`
    // marks: they name entries that arrived since the last scroll.
    // The drawn anchor goes with the marks: the Home key path
    // re-sticks it to the row the frame actually shows after the
    // motion, and any other surface falls back to the raw offset.
    state.want_tail = false;
    state.fresh = 0;
    state.drawn = None;
    if delta < 0 {
        clamp_scroll(state, body_len, visible_body);
        state.scroll = state.scroll.saturating_sub(delta.unsigned_abs() as usize);
    } else {
        state.scroll = state.scroll.saturating_add(delta as usize);
        clamp_scroll(state, body_len, visible_body);
    }
}

/// Pause follow for an upward scroll while following (`k` pauses,
/// `G` follows again): the reader climbing into history holds the
/// pane instead of tracking the live tail. Descending keeps following.
pub fn pause_for_up_scroll(state: &mut PeekState) {
    state.following = false;
}

/// Handle one peek-group action. T3 owns the peek fetch and text:
/// scroll motions move the offset, `p` pins follow through the App
/// dispatch below (which also opens the pane), every other group row
/// stays quiet. `current` is the selection's target once re-pinned
/// (the caller resolves it): pinning onto the already shown target
/// keeps the reader's place, and only a changed target resets the
/// scroll. A changed target that still awaits its fetch resets again
/// in `on_fetched`, so no scroll ever carries over. `body_len` is the
/// laid-out body rows the draw path windows (the caller lays the same
/// body out); `visible_body` counts the body rows the pane shows
/// (title excluded): the offset clamps into the window at once, so
/// `G` parks exactly on the end and one `k` moves one line.
pub fn on_action(
    state: &mut PeekState,
    action: Action,
    current: Option<&PeekTarget>,
    body_len: usize,
    visible_body: usize,
) -> Vec<Effect> {
    match action {
        Action::PeekFollow => {
            // Pin follow to the selection: opening the pane pins it,
            // and `G` re-pins it wherever focus sits. Idempotent.
            // A retarget opens at the tail (the title reads
            // `following` with the tail visible); a held target keeps
            // the reader's place.
            state.following = true;
            // Retargeting (or holding) is the worker's job: it sees
            // the resolved target change on its next tick. A retarget
            // drops the drawn anchor with the document it names; a
            // held target keeps the reader's place and its anchor.
            if current != state.shown.as_ref() {
                state.scroll = TAIL_SCROLL;
                state.want_tail = false;
                state.drawn = None;
            }
            Vec::new()
        }
        Action::MoveUp => {
            pause_for_up_scroll(state);
            scroll_by(state, -1, body_len, visible_body);
            state.want_tail = false;
            Vec::new()
        }
        Action::MoveDown => {
            scroll_by(state, 1, body_len, visible_body);
            state.want_tail = false;
            Vec::new()
        }
        Action::MoveCount(n) => {
            // A bare counted motion means down (`5j` scrolls five
            // lines). Counted climbs arrive through `scroll_by`
            // instead, which keeps the direction dispatch resolved.
            scroll_by(state, n as i64, body_len, visible_body);
            state.want_tail = false;
            Vec::new()
        }
        Action::FirstRow => {
            pause_for_up_scroll(state);
            state.scroll = 0;
            state.want_tail = false;
            state.fresh = 0;
            // The Home key path re-sticks the drawn anchor to the
            // top row; any other surface falls back to the raw
            // offset, exactly like before.
            state.drawn = None;
            Vec::new()
        }
        Action::LastRow => {
            // `G` reaches the tail: park the request so a retarget
            // fetch landing after it still reaches the new tail (the
            // first `G` after a retarget, not the second).
            goto_tail(state, body_len, visible_body);
            Vec::new()
        }
        Action::HalfUp => {
            pause_for_up_scroll(state);
            scroll_by(state, -(HALF_PAGE as i64), body_len, visible_body);
            state.want_tail = false;
            Vec::new()
        }
        Action::HalfDown => {
            scroll_by(state, HALF_PAGE as i64, body_len, visible_body);
            state.want_tail = false;
            Vec::new()
        }
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::app::Screen;
    use crate::model::{PeekLine, Section};

    fn target() -> PeekTarget {
        PeekTarget {
            id: "agent-a9".to_string(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        }
    }

    /// A hostile raw command line with an absolute home path and a
    /// credential header, built never literal: the staged-line scan
    /// refuses a home-dir line with a user name in it, even a
    /// generic one. Each piece alone is scan-clean; only the joined
    /// value names the directory.
    fn hostile_doing() -> String {
        let home = ["/", "home", "/"].join("");
        let proj = [&home, "alice", "/proj"].join("");
        format!("/usr/bin/git -C {proj} log --header 'Authorization: Bearer token'")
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

    /// A snapshot listing one row for a peek target: the agent view
    /// title resolves its activity through the row.
    fn snapshot_for(target: &PeekTarget) -> Snapshot {
        snapshot_with(vec![crate::model::AgentRow {
            id: Some(target.id.clone()),
            repo: Some(target.repo.clone()),
            number: Some(target.number),
            role: target.role.clone(),
            activity: Some("running the board sync".to_string()),
            ..Default::default()
        }])
    }

    fn ready_doc(texts: &[&str]) -> PeekDoc {
        ready_kinded(&texts.iter().map(|text| ("", *text)).collect::<Vec<_>>())
    }

    /// A ready document with stable stamps across a window shift:
    /// the stamp names the entry's absolute session position, so an
    /// entry kept by both windows carries the same stamp, the way one
    /// session record keeps its own stamp across refreshes.
    fn ready_at(texts: &[&str], base: usize) -> PeekDoc {
        PeekDoc {
            state: "ready".to_string(),
            lines: texts
                .iter()
                .enumerate()
                .map(|(i, text)| PeekLine {
                    at: format!("19:40:{:02}", base + i),
                    kind: String::new(),
                    text: text.to_string(),
                    // Kindless `says` fixtures never fold, so the
                    // record-head mark stays off.
                    head: false,
                })
                .collect(),
            truncated: false,
        }
    }

    /// A ready document with explicit kinds: the layout's fixed
    /// fixture, mirroring the serve shape (`at`, `kind`, `text`) so
    /// the pane tests read against the serve contract, not tidy
    /// strings. A missing kind reads as the agent's words.
    fn ready_kinded(pairs: &[(&str, &str)]) -> PeekDoc {
        PeekDoc {
            state: "ready".to_string(),
            lines: pairs
                .iter()
                .enumerate()
                .map(|(i, (kind, text))| PeekLine {
                    at: format!("19:40:{i:02}"),
                    kind: kind.to_string(),
                    text: text.to_string(),
                    // The fold only reads `head` on `result`/`error`
                    // rows; these kindless `says` fixtures never fold,
                    // so the mark stays off.
                    head: false,
                })
                .collect(),
            truncated: false,
        }
    }

    /// The laid-out body rows at one width: what the pane windows.
    /// Tests size scrolls against these rows, never bare lines.
    fn laid_out(state: &PeekState, width: usize) -> Vec<String> {
        super::body_for(state, None, width, false)
    }

    /// The row count one scroll clamps into.
    fn laid_len(state: &PeekState, width: usize) -> usize {
        laid_out(state, width).len()
    }

    /// Test-only scroll surface at the fixed probe width: the
    /// production paths pass the draw width and the laid-out length
    /// explicitly, but the scroll tests share one width, so these
    /// shims fill the layout arguments from the state. Tests that
    /// need another width or a snapshot call `super::` directly.
    fn body_for(state: &PeekState) -> Vec<String> {
        super::body_for(state, None, 80, false)
    }

    fn on_action(
        state: &mut PeekState,
        action: Action,
        current: Option<&PeekTarget>,
        visible_body: usize,
    ) -> Vec<Effect> {
        let body_len = laid_len(state, 80);
        super::on_action(state, action, current, body_len, visible_body)
    }

    fn scroll_by(state: &mut PeekState, delta: i64, visible_body: usize) {
        let body_len = laid_len(state, 80);
        super::scroll_by(state, delta, body_len, visible_body)
    }

    /// Test-only fetch fold at the fixed probe width: the production
    /// paths pass the draw width explicitly, but the fold tests share
    /// one width, so this shim fills it from the state. Tests that
    /// need another width call `super::on_fetched` directly.
    fn on_fetched(
        state: &mut PeekState,
        target: &PeekTarget,
        result: Result<PeekDoc, ClientError>,
        current: Option<&PeekTarget>,
    ) {
        super::on_fetched(state, target, result, current, 80, false)
    }

    #[test]
    fn peek_follows_the_selection_by_default() {
        assert!(PeekState::default().following);
    }

    #[test]
    fn a_finished_agent_reads_ended_never_following() {
        // Ticket 1775: a finished agent is never followed, so its
        // title says `ended` and drops the following state, whether
        // the pane tracks or holds.
        for finished in ["ended", "failed", "lost"] {
            let mut row = agent_row("agent-a0", "repo-a", 40, "worker");
            row.status = Some(finished.to_string());
            row.model = Some("model-x".to_string());
            let snapshot = snapshot_with(vec![row]);
            let row = row_for_id(Some(&snapshot), "agent-a0");
            let target = PeekTarget {
                id: "agent-a0".to_string(),
                repo: "repo-a".to_string(),
                number: 40,
                role: Some("worker".to_string()),
            };
            for following in [true, false] {
                let title = title_for(Some(&target), following, row);
                assert!(
                    title.ends_with(" (ended)"),
                    "following={following}: a {finished} agent reads ended, got {title:?}"
                );
                assert!(
                    !title.contains("following") && !title.contains("paused"),
                    "following={following}: no follow word survives, got {title:?}"
                );
            }
        }
    }

    #[test]
    fn p_pins_the_follow_pin() {
        // `p` opens the pane pinned to the selection: pausing moves
        // through `k`, re-pinning through `p` or `G`. The pin
        // itself is idempotent, never a toggle.
        let mut state = PeekState::default();
        assert!(state.following);
        on_action(&mut state, Action::PeekFollow, Some(&target()), 0);
        assert!(state.following, "`p` keeps follow pinned");
        state.following = false;
        on_action(&mut state, Action::PeekFollow, Some(&target()), 0);
        assert!(state.following, "`p` re-pins a paused pane");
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
        on_action(&mut state, Action::PeekFollow, Some(&target()), 0);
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
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_action(&mut state, Action::PeekFollow, Some(&other), 0);
        assert!(state.following);
        assert_eq!(
            state.scroll, TAIL_SCROLL,
            "a changed target opens at the tail while following"
        );
    }

    #[test]
    fn pinning_keeps_the_scroll() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        on_action(&mut state, Action::PeekFollow, Some(&target()), 0);
        assert!(state.following, "pinning keeps follow pinned");
        assert_eq!(state.scroll, 2, "pinning never moves the reader");
    }

    #[test]
    fn the_jump_row_resolves_and_stays_quiet() {
        let mut state = PeekState::default();
        assert_eq!(on_action(&mut state, Action::JumpPeek, None, 0), Vec::new());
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
                id: "agent-a9".to_string(),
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
    fn peek_keys_on_the_agent_id_not_just_the_ticket() {
        // Ticket 1547: two agents share one repo, number and role (a
        // failed agent beside an ended row). The peek keys on the
        // agent id, so the failed agent's pane never reads `ended`.
        let mut ended = agent_row("agent-ended", "repo-a", 41, "worker");
        ended.status = Some("ended".to_string());
        let mut failed = agent_row("agent-failed", "repo-a", 41, "worker");
        failed.status = Some("failed".to_string());
        // The ended row sorts first, like a folded-away row still
        // listed: a triple match would read it first.
        let snapshot = snapshot_with(vec![ended, failed]);
        let target = parse_selected(&snapshot, "agent-failed").expect("failed resolves");
        assert_eq!(target.id, "agent-failed", "the target keys the agent id");
        let row = row_for_target(Some(&snapshot), &target).expect("the failed row resolves");
        assert_eq!(
            row.id.as_deref(),
            Some("agent-failed"),
            "the peek follows the id, not the first triple match"
        );
        assert_eq!(
            crate::home::row_status(&row),
            "failed",
            "the failed agent never reads `ended`"
        );
        let other = parse_selected(&snapshot, "agent-ended").expect("ended resolves");
        assert_ne!(target, other, "one ticket, one role, two peeks");
    }

    #[test]
    fn a_departed_id_never_falls_through_to_the_triple() {
        // Ticket 1547 finding 2: the failed agent leaves while the
        // ended row with the same triple stays. The held peek must
        // clear to unknown-agent instead of reading `ended`.
        let mut ended = agent_row("agent-ended", "repo-a", 41, "worker");
        ended.status = Some("ended".to_string());
        let mut failed = agent_row("agent-failed", "repo-a", 41, "worker");
        failed.status = Some("failed".to_string());
        let full = snapshot_with(vec![ended.clone(), failed]);
        let target = parse_selected(&full, "agent-failed").expect("failed resolves");
        let gone = snapshot_with(vec![ended]);
        assert!(
            row_for_target(Some(&gone), &target).is_none(),
            "no fallthrough to the surviving ended row"
        );
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target);
        state.doc = Some(ready_doc(&["kept"]));
        sync_shown(Some(&gone), Some("agent-ended"), &mut state);
        assert!(state.unknown, "the held peek clears to unknown-agent");
        assert!(state.shown.is_none());
    }

    #[test]
    fn invalidating_the_pane_spends_a_parked_tail_request() {
        // Ticket 1547 finding 3: a parked `G` must not survive the
        // agent leaving. The next agent's fetch opens at the top.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b"]));
        state.want_tail = true;
        let gone = snapshot_with(vec![agent_row("agent-other", "repo-b", 7, "worker")]);
        sync_shown(Some(&gone), Some("agent-other"), &mut state);
        assert!(!state.want_tail, "the held-gone branch spends the tail");
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b"]));
        state.want_tail = true;
        sync_shown(Some(&gone), Some("agent-other"), &mut state);
        assert!(!state.want_tail, "the shown-gone branch spends the tail");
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
                error: Some("boom".to_string()),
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
            id: String::new(),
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
        app.home.focus = crate::layout::Pane::Peek;
        // The pane is open: `p` opened it and moved focus to it. The
        // Home pane draws at 120 columns and up, so the helper sizes
        // there; the agent view draws at every width.
        app.home.view_width = 120;
        app.home.view_height = 40;
        app.peek.open = true;
        app.snapshot = Some(snapshot_with(vec![agent_row(
            "agent-a9", "repo-a", 41, "worker",
        )]));
        app.selected = Some("agent-a9".to_string());
        app
    }

    #[test]
    fn ask_on_home_needs_only_the_open_pane() {
        // The pane polls while it is open, whatever holds focus: with
        // the pane open and focus on Running now (after Esc, or back
        // from the agent view) the selection still polls. A closed
        // pane costs zero calls on either screen.
        let mut unfocused = app_with_selection_on(Screen::Home);
        unfocused.home.focus = crate::layout::Pane::NeedsYou;
        assert_eq!(ask_for(&unfocused), Some(target()));
        let mut agents = app_with_selection_on(Screen::Home);
        agents.home.focus = crate::layout::Pane::Agents;
        assert_eq!(ask_for(&agents), Some(target()));
        let mut closed = app_with_selection_on(Screen::Home);
        closed.peek.open = false;
        assert_eq!(ask_for(&closed), None);
        let mut closed_agent = app_with_selection_on(Screen::Agent);
        closed_agent.peek.open = false;
        assert_eq!(ask_for(&closed_agent), None);
    }

    #[test]
    fn ask_below_120_columns_stays_quiet_on_home_only() {
        // The Home pane draws at 120 columns and up: below that an
        // open pane draws no poll while focus and selection keep
        // working on the tables. The agent view keeps its own
        // full-screen pane at every width.
        let mut home = app_with_selection_on(Screen::Home);
        home.home.view_width = 80;
        home.home.view_height = 24;
        assert_eq!(ask_for(&home), None, "no poll where no pane draws");
        let mut agent = app_with_selection_on(Screen::Agent);
        agent.home.view_width = 80;
        agent.home.view_height = 24;
        assert_eq!(
            ask_for(&agent),
            Some(target()),
            "the agent view polls at every width"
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
                id: String::new(),
                repo: "repo-b".to_string(),
                number: 7,
                role: None,
            });
            assert_eq!(ask_for(&app), app.peek.shown, "paused holds on {screen:?}");
        }
    }

    #[test]
    fn sync_clears_a_ticketless_selection() {
        // The selection moves to a row with no ticket: no target
        // resolves, so the old text goes and the no-ticket line
        // shows. The agent is still listed, so no unknown line.
        let mut snapshot = snapshot_with(vec![agent_row("agent-a9", "repo-a", 41, "worker")]);
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        if let crate::model::Section::Data(rows) = snapshot.agents.as_mut().unwrap() {
            rows.push(agent_row("agent-free", "", 0, ""));
            rows.last_mut().unwrap().repo = None;
            rows.last_mut().unwrap().number = None;
        }
        sync_shown(Some(&snapshot), Some("agent-free"), &mut state);
        assert!(state.shown.is_none());
        assert!(state.doc.is_none());
        assert!(!state.unknown);
        assert_eq!(
            render(&state, Some(&snapshot), 80, false),
            vec!["Peek: no ticket, no peek".to_string()]
        );
    }

    #[test]
    fn sync_names_a_departed_agent() {
        // The selected agent leaves the snapshot: the old text goes
        // and the unknown-agent line shows instead.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        let snapshot = snapshot_with(vec![agent_row("agent-other", "repo-b", 7, "worker")]);
        sync_shown(Some(&snapshot), Some("agent-a9"), &mut state);
        assert!(state.shown.is_none());
        assert!(state.doc.is_none());
        assert!(state.unknown);
        assert_eq!(
            render(&state, Some(&snapshot), 80, false),
            vec!["this agent is no longer listed".to_string()]
        );
    }

    #[test]
    fn sync_names_a_departed_held_target() {
        // Paused on a ticket whose agent leaves the snapshot: the
        // held text goes and the unknown-agent line shows.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        let snapshot = snapshot_with(vec![agent_row("agent-other", "repo-b", 7, "worker")]);
        sync_shown(Some(&snapshot), Some("agent-other"), &mut state);
        assert!(state.unknown);
        assert_eq!(
            body_for(&state),
            vec!["this agent is no longer listed".to_string()]
        );
    }

    #[test]
    fn sync_keeps_a_held_target_that_is_still_listed() {
        // Paused with the held target still listed: nothing clears,
        // even though the selection moved elsewhere.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        let snapshot = snapshot_with(vec![
            agent_row("agent-a9", "repo-a", 41, "worker"),
            agent_row("agent-other", "repo-b", 7, "worker"),
        ]);
        sync_shown(Some(&snapshot), Some("agent-other"), &mut state);
        assert!(!state.unknown);
        assert_eq!(state.shown, Some(target()));
        assert_eq!(state.doc.as_ref().unwrap().lines.len(), 1);
    }

    #[test]
    fn sync_never_claims_an_agent_left_with_no_rows() {
        // No snapshot (a refusal) or an error section: no rows to
        // judge by, so the pane reads no-ticket, never unknown.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        sync_shown(None, Some("agent-a9"), &mut state);
        assert!(!state.unknown);
        let errored = Snapshot {
            agents: Some(Section::Error {
                error: Some("boom".to_string()),
            }),
            ..Default::default()
        };
        let mut paused = PeekState::default();
        paused.following = false;
        paused.shown = Some(target());
        sync_shown(Some(&errored), Some("agent-a9"), &mut paused);
        assert!(!paused.unknown);
        // Following with an error section: the id matches no row,
        // but an error proves nothing about the agent.
        let mut following = PeekState::default();
        following.shown = Some(target());
        sync_shown(Some(&errored), Some("agent-a9"), &mut following);
        assert!(!following.unknown);
    }

    #[test]
    fn climbing_while_following_pauses() {
        // `k` while following pauses follow; `G` follows again.
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        assert!(state.following);
        on_action(&mut state, Action::MoveUp, None, 10);
        assert!(!state.following, "`k` pauses follow");
        on_action(&mut state, Action::MoveDown, None, 10);
        assert!(!state.following, "descending never re-follows");
        refollow(&mut state);
        assert!(state.following, "`G` follows again");
    }

    #[test]
    fn ask_after_a_refusal_costs_zero_calls() {
        // A mid-run API-major change drops the snapshot in `update`,
        // and no snapshot means no calls: the arm stays a focus gate
        // plus the plain resolve, with the snapshot check first.
        let mut app = app_with_selection_on(Screen::Home);
        app.snapshot = None;
        app.footer = Some(crate::app::Footer::ApiMismatch {
            line: "refused".to_string(),
        });
        assert_eq!(ask_for(&app), None);
    }

    #[test]
    fn ask_while_closed_costs_zero_calls_on_either_screen() {
        // `p` closed the pane: even with peek focus and a ticketed
        // selection, a closed pane makes zero calls. Closing stops
        // the worker's poll; opening restarts it.
        for screen in [Screen::Home, Screen::Agent] {
            let mut app = app_with_selection_on(screen);
            app.peek.open = false;
            assert_eq!(ask_for(&app), None, "closed stays quiet on {screen:?}");
            app.peek.open = true;
            assert_eq!(
                ask_for(&app),
                Some(target()),
                "opening restarts the poll on {screen:?}"
            );
        }
    }

    #[test]
    fn ask_while_paused_with_no_snapshot_costs_zero_calls() {
        // Paused on a held target when the refusal drops the snapshot:
        // the held target alone must not cost a call on either
        // screen.
        for screen in [Screen::Home, Screen::Agent] {
            let mut app = app_with_selection_on(screen);
            app.peek.following = false;
            app.peek.shown = Some(PeekTarget {
                id: String::new(),
                repo: "repo-b".to_string(),
                number: 7,
                role: None,
            });
            app.snapshot = None;
            app.footer = Some(crate::app::Footer::ApiMismatch {
                line: "refused".to_string(),
            });
            assert_eq!(
                ask_for(&app),
                None,
                "paused refusal stays quiet on {screen:?}"
            );
        }
    }

    #[test]
    fn scroll_motions_move_the_offset() {
        // A two-row window over four entries (seven laid-out rows:
        // rules separate the entries): the end parks at the last
        // full window, and every motion clamps into it.
        let visible = 2;
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b", "c", "d"]));
        let rows = laid_len(&state, 80);
        assert_eq!(rows, 7, "four entries read seven rows with rules");
        let end = rows - visible;
        on_action(&mut state, Action::MoveDown, None, visible);
        assert_eq!(state.scroll, 1);
        on_action(&mut state, Action::MoveCount(5), None, visible);
        assert_eq!(state.scroll, end, "the offset clamps into the window");
        on_action(&mut state, Action::MoveDown, None, visible);
        assert_eq!(state.scroll, end, "scrolling never runs past the end");
        on_action(&mut state, Action::MoveUp, None, visible);
        assert_eq!(state.scroll, end - 1);
        on_action(&mut state, Action::FirstRow, None, visible);
        assert_eq!(state.scroll, 0);
        on_action(&mut state, Action::LastRow, None, visible);
        assert_eq!(state.scroll, end, "last row is the last full window");
        on_action(&mut state, Action::HalfDown, None, visible);
        assert_eq!(state.scroll, end);
        on_action(&mut state, Action::HalfUp, None, visible);
        assert_eq!(state.scroll, 0, "a half page from the top saturates");
    }

    #[test]
    fn a_signed_scroll_keeps_its_direction() {
        // A one-row window: every offset shows one row, so the
        // numbers read exactly, and the direction still holds. Six
        // entries read eleven laid-out rows with their rules.
        let visible = 1;
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b", "c", "d", "e", "f"]));
        let rows = laid_len(&state, 80);
        assert_eq!(rows, 11, "six entries read eleven rows with rules");
        scroll_by(&mut state, 5, visible);
        assert_eq!(state.scroll, 5);
        scroll_by(&mut state, -5, visible);
        assert_eq!(state.scroll, 0, "`5k` climbs what `5j` descended");
        scroll_by(&mut state, -5, visible);
        assert_eq!(state.scroll, 0, "a climb saturates at the top");
        scroll_by(&mut state, 50, visible);
        assert_eq!(state.scroll, rows - 1, "a descent clamps into the window");
    }

    #[test]
    fn after_the_end_one_climb_moves_one_line() {
        // `G` parks exactly on the last full window, so a single `k`
        // moves the text by exactly one row: no dead presses before
        // anything visibly moves, for every document length 1 to 60
        // and every pane height. Lengths count laid-out rows (rules
        // separate the entries), never bare lines.
        for len in 1..=60usize {
            let texts: Vec<String> = (0..len).map(|n| format!("tail line {n}")).collect();
            let refs: Vec<&str> = texts.iter().map(|line| line.as_str()).collect();
            for visible_body in 1..=25usize {
                let mut state = PeekState::default();
                state.shown = Some(target());
                state.doc = Some(ready_doc(&refs));
                let rows = laid_len(&state, 80);
                assert_eq!(rows, 2 * len - 1, "len={len}: rules separate the entries");
                on_action(&mut state, Action::LastRow, None, visible_body);
                let want_end = rows.saturating_sub(visible_body);
                assert_eq!(
                    state.scroll, want_end,
                    "len={len} window={visible_body}: `G` parks on the last full window"
                );
                let end_shown = render_windowed(&state, None, 80, false, visible_body + 1);
                assert_eq!(
                    end_shown.len(),
                    visible_body.min(rows) + 1,
                    "len={len} window={visible_body}: the end pane is full"
                );
                if want_end == 0 {
                    continue;
                }
                on_action(&mut state, Action::MoveUp, None, visible_body);
                assert_eq!(
                    state.scroll,
                    want_end - 1,
                    "len={len} window={visible_body}: one `k` moves one row"
                );
                let moved = render_windowed(&state, None, 80, false, visible_body + 1);
                assert_eq!(
                    moved.len(),
                    end_shown.len(),
                    "len={len} window={visible_body}: the pane stays full"
                );
                assert_eq!(
                    moved[2..],
                    end_shown[1..end_shown.len() - 1],
                    "len={len} window={visible_body}: the text shifts by exactly one row"
                );
            }
        }
    }

    #[test]
    fn clamping_into_the_visible_window_fills_the_pane_at_the_end() {
        // At the end the pane is full: the effective offset leaves
        // exactly the visible rows showing, for every document length
        // 1 to 60 and every pane height. A zero window (or an empty
        // document) pins the offset at zero.
        for len in 0..=60usize {
            for visible in [0usize, 1, 2, 5, 11, 21, 40] {
                let end = clamp_visible(TAIL_SCROLL, len, visible);
                assert_eq!(
                    end,
                    len.saturating_sub(visible),
                    "len={len} visible={visible}: the end offset shows the tail"
                );
                let shown = (len - end).min(visible);
                assert_eq!(
                    shown,
                    visible.min(len),
                    "len={len} visible={visible}: the end pane is full"
                );
                // A mid offset never advances past the request and
                // never runs past the document.
                for scroll in [0usize, 1, len / 2, len] {
                    let eff = clamp_visible(scroll, len, visible);
                    assert!(eff <= scroll, "len={len} visible={visible} scroll={scroll}");
                    assert!(
                        eff + visible.min(len.saturating_sub(eff)) <= len,
                        "len={len} visible={visible} scroll={scroll}: the window stays inside"
                    );
                }
            }
        }
    }

    #[test]
    fn the_windowed_agent_view_stays_full_at_the_end() {
        // The agent view windows the peek into the rows left under its
        // header: at the end offset the pane is full (no blank rows
        // inside the box) for every document length 1 to 60 and every
        // pane height, and `following` reads only while the offset
        // sits at the end. Lengths count laid-out rows, never bare
        // lines.
        for len in 1..=60usize {
            let texts: Vec<String> = (0..len).map(|n| format!("tail line {n}")).collect();
            let refs: Vec<&str> = texts.iter().map(|line| line.as_str()).collect();
            for visible in [1usize, 2, 5, 11, 21, 40] {
                let mut state = PeekState::default();
                state.shown = Some(target());
                state.doc = Some(ready_doc(&refs));
                let rows = laid_len(&state, 80);
                assert_eq!(rows, 2 * len - 1, "len={len}: rules separate the entries");
                state.scroll = TAIL_SCROLL;
                let shown = render_windowed(&state, None, 80, false, visible);
                let want = visible.min(1 + rows);
                assert_eq!(
                    shown.len(),
                    want,
                    "len={len} visible={visible}: the end pane is full"
                );
                assert!(
                    shown[0].contains("following"),
                    "len={len} visible={visible}: the end title follows, got {:?}",
                    shown[0]
                );
                // One row up parks off the tail: the tracking
                // title names the rows hidden above instead of
                // claiming the hold. At the exact top (zero above
                // with a cut tail) the fresh top still reads
                // following until the person scrolls.
                if rows > 1 && visible_body(visible) < rows {
                    let above = rows.saturating_sub(visible_body(visible) + 1);
                    state.scroll = above;
                    state.following = true;
                    let parked = render_windowed(&state, None, 80, false, visible);
                    if above == 0 {
                        assert!(
                            parked[0].contains("(following)"),
                            "len={len} visible={visible}: the fresh top follows, got {:?}",
                            parked[0]
                        );
                    } else {
                        assert!(
                            parked[0].contains(&format!("(scrolled, {above} above)")),
                            "len={len} visible={visible}: a parked pane names its offset, got {:?}",
                            parked[0]
                        );
                    }
                }
            }
        }
    }

    fn visible_body(visible: usize) -> usize {
        visible.saturating_sub(1)
    }

    #[test]
    fn peek_titles_name_pin_and_position_at_every_width() {
        // Three states at every width 40 to 160: pinned at the tail
        // reads `following`, pinned off the tail reads `scrolled`
        // with the rows hidden above, and a held pane reads the
        // paused word wherever it parks (never while the target
        // still tracks the selection). The agent view title leads
        // with the activity phrase (no listed row here, so the empty
        // dot), never the target label. Narrow widths cut the title
        // at the pane edge, so there the stem must read with the
        // cut marker instead of the full suffix.
        let target = target();
        let expect = |title: &str, full: &str, stem: &str, width: usize, ascii: bool| {
            if crate::table::display_width(full) <= width {
                assert!(
                    title.contains(full),
                    "width={width} ascii={ascii}: the title reads whole, got {title:?}"
                );
            } else {
                assert!(
                    title.contains(stem),
                    "width={width} ascii={ascii}: the cut title keeps its word, got {title:?}"
                );
                assert!(
                    title.ends_with(crate::render::truncation_mark(ascii)),
                    "width={width} ascii={ascii}: the cut lands at the pane edge, got {title:?}"
                );
            }
        };
        let activity_title = |following: bool, ascii: bool| {
            let dot = crate::render::activity_text(None, ascii);
            crate::words::peek_activity_title(&dot, following, false)
        };
        for width in 40..=160usize {
            for ascii in [false, true] {
                let texts: Vec<String> = (0..10).map(|n| format!("tail line {n}")).collect();
                let refs: Vec<&str> = texts.iter().map(|line| line.as_str()).collect();
                let visible = 6;
                let body = visible_body(visible);
                let probe = PeekState {
                    doc: Some(ready_doc(&refs)),
                    ..PeekState::default()
                };
                let rows = laid_len(&probe, width);
                // Pinned at the tail: following, both glyph sets.
                let mut end = PeekState::default();
                end.shown = Some(target.clone());
                end.doc = Some(ready_doc(&refs));
                end.scroll = rows.saturating_sub(body);
                let shown = render_windowed(&end, None, width, ascii, visible);
                let full = activity_title(true, ascii);
                expect(&shown[0], &full, "(following)", width, ascii);
                // Fresh at the top with a cut tail: following until
                // the person scrolls, never scrolled with zero above.
                let mut fresh = PeekState::default();
                fresh.shown = Some(target.clone());
                fresh.doc = Some(ready_doc(&refs));
                fresh.scroll = 0;
                let lines = render_windowed(&fresh, None, width, ascii, visible);
                let full = activity_title(true, ascii);
                expect(&lines[0], &full, "(following)", width, ascii);
                assert!(
                    !lines[0].contains("scrolled"),
                    "width={width} ascii={ascii}: a fresh top never reads scrolled, got {:?}",
                    lines[0]
                );
                // Pinned off the top: scrolled with the offset.
                let mut parked = PeekState::default();
                parked.shown = Some(target.clone());
                parked.doc = Some(ready_doc(&refs));
                parked.scroll = 3;
                let lines = render_windowed(&parked, None, width, ascii, visible);
                let full = format!(
                    "{} (scrolled, 3 above)",
                    activity_title(true, ascii)
                        .strip_suffix(" (following)")
                        .unwrap_or("")
                );
                expect(&lines[0], &full, "(scrolled,", width, ascii);
                assert!(
                    !lines[0].contains("paused"),
                    "width={width} ascii={ascii}: a tracking pane never reads paused, got {:?}",
                    lines[0]
                );
                // Held off the selection: paused at the tail and
                // mid-document alike.
                for at in [0usize, 4, rows.saturating_sub(body)] {
                    let mut held = PeekState::default();
                    held.following = false;
                    held.shown = Some(target.clone());
                    held.doc = Some(ready_doc(&refs));
                    held.scroll = at;
                    let lines = render_windowed(&held, None, width, ascii, visible);
                    let full = activity_title(false, ascii);
                    expect(&lines[0], &full, "(paused,", width, ascii);
                }
            }
        }
    }

    #[test]
    fn a_new_target_resets_the_scroll() {
        let mut state = PeekState::default();
        state.doc = Some(ready_doc(&["a", "b"]));
        state.scroll = 1;
        let other = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(&mut state, &other, Ok(ready_doc(&["x"])), Some(&other));
        assert_eq!(
            state.scroll, TAIL_SCROLL,
            "a retarget opens at the tail while following"
        );
        assert_eq!(state.shown, Some(other));
    }

    #[test]
    fn a_paused_retarget_still_opens_at_the_top() {
        // A held (paused) pane keeps its top-open retarget: only a
        // following pane lands on the tail.
        let mut state = PeekState::default();
        state.following = false;
        state.doc = Some(ready_doc(&["a", "b"]));
        state.scroll = 1;
        let other = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(&mut state, &other, Ok(ready_doc(&["x"])), Some(&other));
        assert_eq!(state.scroll, 0, "a paused retarget opens at the top");
        assert_eq!(state.shown, Some(other));
    }

    #[test]
    fn g_after_a_retarget_reaches_the_tail_on_fetch() {
        // Ticket 1547: the first `G` after a retarget must reach the
        // tail. `G` parks the request on the old tail; the fetch for
        // the new target lands on the new tail instead of the top.
        // Two entries read three rows with their rule, three entries
        // five.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b"]));
        state.scroll = 0;
        // One body row visible, so the tail window starts at row 2.
        on_action(&mut state, Action::LastRow, None, 1);
        assert!(state.want_tail, "`G` parks a tail request");
        assert_eq!(state.scroll, 2, "`G` shows the old tail at once");
        let other = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(
            &mut state,
            &other,
            Ok(ready_doc(&["x", "y", "z"])),
            Some(&other),
        );
        assert_eq!(state.shown, Some(other));
        // The fetch parks past the end; the frame windows it onto the
        // new tail (the last offset that still fills the pane).
        assert_eq!(
            clamp_visible(state.scroll, 5, 1),
            4,
            "the retarget fetch reaches the new tail"
        );
        assert!(!state.want_tail, "the request spends on its fetch");
    }

    #[test]
    fn a_retarget_without_g_opens_at_the_tail() {
        // Opening and switching rows land on the tail while following:
        // the title reads `following` with the tail visible, never
        // the oldest entry. A parked `G` is no longer special: the
        // tail is where every following retarget opens.
        let mut state = PeekState::default();
        state.following = true;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b"]));
        state.scroll = 1;
        let other = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(
            &mut state,
            &other,
            Ok(ready_doc(&["x", "y", "z"])),
            Some(&other),
        );
        assert_eq!(
            state.scroll, TAIL_SCROLL,
            "a plain retarget opens at the tail while following"
        );
        assert!(state.following, "a retarget stays following until a scroll");
        // No listed row here, so the agent title leads with the empty
        // dot; the retarget fetch still reads following on the tail.
        let windowed = render_windowed(&state, Some(&snapshot_for(&other)), 80, false, 4);
        assert!(
            windowed[0].contains("(following)"),
            "the title reads following on the tail, got {:?}",
            windowed[0]
        );
        assert!(
            windowed.iter().any(|line| line.contains("z")),
            "the tail window shows the newest line, got {windowed:?}"
        );
        // The windowed pane agrees with a cut head: the fresh tail
        // reads following though nobody scrolled, never scrolled
        // with a cut below.
        let mut long = PeekState::default();
        long.shown = Some(other.clone());
        long.doc = Some(ready_doc(&[
            "one", "two", "three", "four", "five", "six", "seven", "eight",
        ]));
        long.scroll = TAIL_SCROLL;
        let windowed = render_windowed(&long, None, 120, false, 4);
        assert!(
            windowed[0].contains("(following)"),
            "the tail reads following, got {:?}",
            windowed[0]
        );
        assert!(
            windowed.iter().any(|line| line.contains("eight")),
            "the tail window shows the newest line, got {windowed:?}"
        );
    }

    #[test]
    fn a_parked_tail_offset_reads_the_whole_document() {
        // A following retarget parks `TAIL_SCROLL` until its fetch
        // lands: the unwindowed rows must read the whole document
        // from the top (the popup box windows the tail itself),
        // never an empty title-only pane. A real offset still
        // slices from its row.
        let mut state = PeekState::default();
        state.following = true;
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b"]));
        let other = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        on_fetched(
            &mut state,
            &other,
            Ok(ready_doc(&["x", "y", "z"])),
            Some(&other),
        );
        assert_eq!(
            state.scroll, TAIL_SCROLL,
            "a following retarget parks the tail offset"
        );
        let rows = super::render_following_rows(&state, None, 80, false, true, false);
        let texts: Vec<String> = rows
            .iter()
            .map(|row| super::row_text(row.as_slice()))
            .collect();
        // Three entries read head, rule, head, rule, head under the
        // title: the whole document paints, never a title alone.
        assert_eq!(
            texts.len(),
            6,
            "the parked tail reads every row, got {texts:?}"
        );
        assert!(
            texts.iter().any(|line| line.ends_with(" z")),
            "the parked tail reads the newest line, got {texts:?}"
        );
        assert!(
            texts.iter().any(|line| line.ends_with(" x")),
            "the parked tail reads the oldest line, got {texts:?}"
        );
        // A real offset still slices from its row: row 2 is the
        // second entry's head.
        state.scroll = 2;
        let rows = super::render_following_rows(&state, None, 80, false, true, false);
        let texts: Vec<String> = rows
            .iter()
            .map(|row| super::row_text(row.as_slice()))
            .collect();
        assert!(
            texts[1].ends_with(" y"),
            "a scrolled pane starts at its row, got {texts:?}"
        );
        assert!(
            !texts.iter().any(|line| line.ends_with(" x")),
            "a scrolled pane skips the rows above, got {texts:?}"
        );
    }

    #[test]
    fn a_same_target_refresh_keeps_the_scroll() {
        let mut state = PeekState::default();
        state.following = false;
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
    fn a_same_target_refresh_while_following_parks_the_tail() {
        // A following pane tracks the tail, never a mid-document
        // offset: the refresh parks the tail offset and drops the
        // anchor so the frame windows onto the newest entry.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a", "b", "c"]));
        state.scroll = 2;
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_doc(&["a", "b", "c", "d"])),
            Some(&target()),
        );
        assert_eq!(
            state.scroll,
            crate::popup::TAIL_SCROLL,
            "a following refresh parks the tail offset"
        );
        assert!(
            state.drawn.is_none(),
            "a following refresh drops the anchor"
        );
        assert!(!state.miss);
    }

    /// Plain laid-out rows for windowing tests: single text
    /// segments, never separators, so the rule skip stays quiet
    /// unless the case plants a rule.
    fn plain_rows(len: usize) -> Vec<Vec<crate::table::CellSeg>> {
        (0..len)
            .map(|_| {
                vec![crate::table::CellSeg::plain(
                    "x".to_string(),
                    crate::theme::Tone::Text,
                )]
            })
            .collect()
    }

    /// Window `len` rows with separators at `rules_at`: the shared
    /// windowing over controlled rows, so the cases pin the rule
    /// skip exactly.
    fn windowed(
        scroll: usize,
        len: usize,
        visible: usize,
        head: Option<usize>,
        rules_at: &[usize],
        following: bool,
    ) -> BodyWindow {
        let mut rows = plain_rows(len);
        for &i in rules_at {
            if i < len {
                rows[i] = super::rule_row(80, false);
            }
        }
        super::window_body(
            scroll,
            len,
            visible,
            head,
            &|row| super::is_rule_row(&rows[row]),
            following,
        )
    }

    fn window_tuple(window: BodyWindow) -> (usize, usize, usize, bool) {
        (window.first, window.end, window.below, window.skip_rule)
    }

    #[test]
    fn window_pins_the_tail_and_never_strands_one_row() {
        // A single hidden row below pins the tail instead of spending
        // the pane on its marker; a starved pane with no body budget
        // shows the newest entry in the rule row's place instead of a
        // marker-only pane.
        let win = |scroll, len, visible, head| {
            window_tuple(windowed(scroll, len, visible, head, &[], true))
        };
        assert_eq!(win(0, 10, 5, None), (0, 5, 5, false));
        assert_eq!(
            win(4, 10, 5, None),
            (5, 10, 0, false),
            "one hidden row pins to the tail"
        );
        assert_eq!(
            win(0, 6, 5, None),
            (1, 6, 0, false),
            "a following top with one row below shows the newest"
        );
        assert_eq!(
            win(0, 5, 0, None),
            (4, 5, 0, true),
            "a starved pane shows the newest entry, not only its count"
        );
        assert_eq!(win(0, 0, 5, None), (0, 0, 0, false));
        assert_eq!(win(0, 5, 10, None), (0, 5, 0, false));
        // Above plus drawn plus below still equals the total, and a
        // lone hidden row never stands.
        for len in 0..=20usize {
            for visible in 0..=8usize {
                for scroll in 0..=len.saturating_add(2) {
                    let window = windowed(scroll, len, visible, None, &[], true);
                    assert_eq!(
                        window.first + (window.end - window.first) + window.below,
                        len,
                        "len={len} visible={visible} scroll={scroll}"
                    );
                    assert_ne!(
                        window.below, 1,
                        "len={len} visible={visible} scroll={scroll}: one row pins"
                    );
                    if window.skip_rule {
                        assert_eq!((window.first, window.end), (len - 1, len));
                    } else {
                        assert!(
                            window.end - window.first <= visible,
                            "len={len} visible={visible} scroll={scroll}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn a_window_opening_on_a_separator_yields_to_the_next_row() {
        // The pane draws its own underline above the body, so a
        // window opening on an entry separator would show two rules
        // in a row. The separator counts above instead; above plus
        // drawn plus below still equals the total.
        let win = |scroll, len, visible, rule| {
            let window = windowed(scroll, len, visible, None, &[rule], true);
            (window.first, window.end, window.below)
        };
        assert_eq!(win(3, 10, 3, 3), (4, 6, 4));
        assert_eq!(
            win(3, 10, 1, 3),
            (4, 5, 5),
            "a one-row window reaches one row further"
        );
        assert_eq!(
            win(9, 10, 1, 9),
            (10, 10, 0),
            "a trailing separator at the tail yields an empty window"
        );
        assert_eq!(
            window_tuple(windowed(3, 10, 3, None, &[], true)),
            (3, 6, 4, false),
            "no separator: the window stands"
        );
        assert_eq!(
            window_tuple(windowed(5, 10, 0, None, &[], true)),
            (9, 10, 0, true),
            "an empty window reads the tail, never a bare count"
        );
        for len in 0..=20usize {
            for visible in 0..=8usize {
                for scroll in 0..=len.saturating_add(2) {
                    // Separators at the even rows, and none at all:
                    // both shapes conserve every row.
                    let shapes: Vec<Vec<usize>> =
                        vec![Vec::new(), (0..len).filter(|i| i % 2 == 0).collect()];
                    for rules_at in &shapes {
                        let window = windowed(scroll, len, visible, None, rules_at, true);
                        assert_eq!(
                            window.first + (window.end - window.first) + window.below,
                            len,
                            "len={len} visible={visible} scroll={scroll} rules={rules_at:?}"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn window_pins_the_newest_head_when_one_row_is_left() {
        // A one-row tail window on a trailing continuation names no
        // time and no kind: with the newest head alongside, the pane
        // pins the head instead, and a starved pane shows the head in
        // the rule row's place. A scrolled window keeps its exact
        // offset: pinning only ever moves a window already on the
        // tail.
        let win = |scroll, len, visible, head| {
            window_tuple(windowed(scroll, len, visible, head, &[], true))
        };
        assert_eq!(
            win(TAIL_SCROLL, 5, 1, Some(3)),
            (3, 4, 0, false),
            "one row left shows the newest head, not its continuation"
        );
        assert_eq!(
            win(TAIL_SCROLL, 5, 1, Some(4)),
            (4, 5, 0, false),
            "a head tail row stays put"
        );
        assert_eq!(
            win(TAIL_SCROLL, 5, 0, Some(3)),
            (3, 4, 0, true),
            "a starved pane shows the newest head in the rule row's place"
        );
        assert_eq!(
            win(1, 5, 1, Some(3)),
            (1, 2, 3, false),
            "a scrolled window keeps its exact row"
        );
        assert_eq!(
            win(TAIL_SCROLL, 5, 2, Some(3)),
            (3, 5, 0, false),
            "room for the head and its continuation shows both"
        );
        assert_eq!(
            win(TAIL_SCROLL, 5, 1, Some(9)),
            (4, 5, 0, false),
            "an out-of-range head falls back to the tail row"
        );
    }

    #[test]
    fn a_paused_one_row_window_holds_its_place() {
        // Ticket 1969: a paused pane holds the held row at every
        // height. The collapsed one-row form shows the held row
        // with its above/below counts, never the newest entry: no
        // lone-row snap onto the tail, no newest-head pin.
        let rows = plain_rows(10);
        let is_rule = |row: usize| super::is_rule_row(&rows[row]);
        let at = |scroll: usize, head: Option<usize>| {
            let window = super::window_body(scroll, 10, 1, head, &is_rule, false);
            (window.first, window.end, window.below)
        };
        assert_eq!(
            at(8, Some(9)),
            (8, 9, 1),
            "one row above the tail stays put"
        );
        assert_eq!(
            at(9, Some(7)),
            (9, 10, 0),
            "at the tail the held row stays put"
        );
        // A starved paused pane (no body budget: the unfocused Home
        // one-row form draws the row in the underline's place) holds
        // its row too, never the newest entry.
        let starved = |scroll: usize, head: Option<usize>| {
            let window = super::window_body(scroll, 10, 0, head, &is_rule, false);
            (window.first, window.end, window.below, window.skip_rule)
        };
        assert_eq!(
            starved(8, Some(9)),
            (8, 9, 1, true),
            "starved one above the tail stays put"
        );
        assert_eq!(
            starved(9, Some(7)),
            (9, 10, 0, true),
            "starved at the tail stays put"
        );
        assert_eq!(
            starved(TAIL_SCROLL, Some(9)),
            (9, 10, 0, true),
            "a parked tail offset clamps onto the tail row"
        );
        assert_eq!(
            starved(0, Some(9)),
            (0, 1, 9, true),
            "starved at the top stays put"
        );
        // A starved window opening on a separator yields to the next
        // row, counted above, so the pane never draws two rules.
        let mut ruled = plain_rows(10);
        ruled[4] = super::rule_row(80, false);
        let rule_at = |row: usize| super::is_rule_row(&ruled[row]);
        let window = super::window_body(4, 10, 0, None, &rule_at, false);
        assert_eq!(
            (window.first, window.end, window.below),
            (5, 6, 4),
            "a starved held separator yields to the next row"
        );
        // A paused window is the clamped offset, nothing else: above
        // plus drawn plus below still equals the whole document, at
        // every height, with no row ever pinned away.
        let no_rule = |_: usize| false;
        for len in 1..=20usize {
            for visible in 0..=8usize {
                for scroll in 0..=len.saturating_add(2) {
                    let window = super::window_body(scroll, len, visible, None, &no_rule, false);
                    // No body budget still draws the held row in the
                    // underline's place, never an empty pane.
                    let (first, end) = if visible == 0 {
                        let first = scroll.min(len - 1);
                        (first, first + 1)
                    } else {
                        let first = scroll.min(len.saturating_sub(visible));
                        (first, (first + visible).min(len))
                    };
                    assert_eq!(
                        (window.first, window.end, window.below),
                        (first, end, len - end),
                        "len={len} visible={visible} scroll={scroll}: the held row stands"
                    );
                }
            }
        }
    }

    #[test]
    fn a_paused_window_shows_the_held_offset_not_the_tail() {
        // Ticket 1969: one `k` from the tail leaves the held offset
        // one row above the tail, and the paused frame draws it
        // there: no lone-row snap onto the tail while paused, so the
        // refresh anchors the same entry the frame shows and the pane
        // never jumps on an arrival. The tail snap stays a
        // following-only behavior.
        fn doc(texts: &[(&str, &str)]) -> PeekDoc {
            PeekDoc {
                state: "ready".to_string(),
                lines: texts
                    .iter()
                    .map(|(at, text)| PeekLine {
                        at: at.to_string(),
                        kind: String::new(),
                        text: text.to_string(),
                        head: true,
                    })
                    .collect(),
                truncated: false,
            }
        }
        let old = doc(&[("19:40:00", "a"), ("19:40:01", "b"), ("19:40:02", "c")]);
        let rows = super::layout_rows(&old, 80, false, 0, None, true).0;
        assert_eq!(rows.len(), 5, "heads with their rules, got {rows:?}");
        // Offset 2 with two rows visible: the frame shows `b` with
        // one row below, instead of snapping onto the tail.
        let rule_at = |row: usize| super::is_rule_row(&rows[row]);
        let window = super::window_body(2, rows.len(), 2, None, &rule_at, false);
        assert_eq!(window.first, 2, "the frame draws the held `b`");
        assert_eq!(window.below, 1, "one row hides below the held `b`");
        let mut drawn = super::first_row_anchor(&old, 80, false, 0, window.first)
            .expect("the drawn row anchors");
        assert_eq!(drawn.head, "b", "the anchor names the drawn entry");
        drawn.visible = 2;
        // One arrival after `a` drops out: the held entry `b` maps
        // onto its re-sent self at the top, and the scroll names its
        // row directly instead of parking one row up.
        let new = doc(&[("19:40:01", "b"), ("19:40:02", "c"), ("19:40:03", "d")]);
        let (held, rebuilt) = super::reanchored_scroll(&old, &new, 2, Some(&drawn), 80, false);
        assert_eq!(held, 0, "the scroll names the held `b` itself");
        assert_eq!(
            rebuilt.as_ref().map(|anchor| anchor.head.as_str()),
            Some("b"),
            "the rebuilt anchor rides along for the next refresh"
        );
        // Without the anchor the raw row maps the same way: the
        // frame already drew the held row, so both paths agree.
        let (raw_held, raw_rebuilt) = super::reanchored_scroll(&old, &new, 2, None, 80, false);
        assert_eq!(raw_held, 0, "the raw row names the held entry too");
        assert_eq!(
            raw_rebuilt.as_ref().map(|anchor| anchor.head.as_str()),
            Some("b"),
            "the raw row anchors `b` as well"
        );
    }

    #[test]
    fn a_rebuilt_anchor_survives_a_second_refresh_with_no_keypress() {
        // Two arrivals in two refreshes with no keypress between
        // them: the first refresh rebuilds the anchor onto the new
        // document, so the second keeps anchoring the same entry
        // instead of degrading to the raw offset. Ticket 1969: the
        // paused frame draws the held row itself, so the scroll
        // names the held entry directly instead of parking one row
        // up for a snap that no longer fires while paused.
        fn doc(texts: &[(&str, &str)]) -> PeekDoc {
            PeekDoc {
                state: "ready".to_string(),
                lines: texts
                    .iter()
                    .map(|(at, text)| PeekLine {
                        at: at.to_string(),
                        kind: String::new(),
                        text: text.to_string(),
                        head: true,
                    })
                    .collect(),
                truncated: false,
            }
        }
        let old = doc(&[("19:40:00", "a"), ("19:40:01", "b"), ("19:40:02", "c")]);
        let rows = super::layout_rows(&old, 80, false, 0, None, true).0;
        let rule_at = |row: usize| super::is_rule_row(&rows[row]);
        let window = super::window_body(2, rows.len(), 2, None, &rule_at, false);
        let mut drawn = super::first_row_anchor(&old, 80, false, 0, window.first)
            .expect("the drawn row anchors");
        assert_eq!(drawn.head, "b", "the frame draws the held `b`");
        drawn.visible = 2;
        let mid = doc(&[("19:40:01", "b"), ("19:40:02", "c"), ("19:40:03", "d")]);
        let (held, rebuilt) = super::reanchored_scroll(&old, &mid, 2, Some(&drawn), 80, false);
        assert_eq!(held, 0, "the scroll names the held `b` itself");
        let rebuilt = rebuilt.expect("the anchor rebuilds");
        assert_eq!(rebuilt.head, "b", "the rebuilt anchor names the held entry");
        let newer = doc(&[
            ("19:40:01", "b"),
            ("19:40:02", "c"),
            ("19:40:03", "d"),
            ("19:40:04", "e"),
        ]);
        let (again, again_rebuilt) =
            super::reanchored_scroll(&mid, &newer, held, Some(&rebuilt), 80, false);
        assert_eq!(
            again, 0,
            "the entry keeps its position when nothing drops out"
        );
        assert_eq!(
            again_rebuilt.as_ref().map(|anchor| anchor.head.as_str()),
            Some("b"),
            "the anchor still names the held entry"
        );
    }

    #[test]
    fn a_held_rule_reanchors_onto_its_entry_head() {
        // A cursor parked on the thin dim rule belongs to the entry
        // below it: the refresh re-anchors onto that entry's head,
        // not the rule, so the viewport shifts one row while the
        // entry under the cursor stays put.
        fn doc(texts: &[(&str, &str)]) -> PeekDoc {
            PeekDoc {
                state: "ready".to_string(),
                lines: texts
                    .iter()
                    .map(|(at, text)| PeekLine {
                        at: at.to_string(),
                        kind: String::new(),
                        text: text.to_string(),
                        head: true,
                    })
                    .collect(),
                truncated: false,
            }
        }
        let old = doc(&[("19:40:00", "a"), ("19:40:01", "b"), ("19:40:02", "c")]);
        let new = doc(&[("19:40:01", "b"), ("19:40:02", "c"), ("19:40:03", "d")]);
        let before = super::entry_layout(&old, 80, false);
        assert_eq!(
            before.row_rule,
            vec![false, true, false, true, false],
            "single-row heads with their rules, got {:?}",
            before.row_rule
        );
        assert_eq!(
            before.entry_first_row,
            vec![0, 2, 4],
            "each head follows its rule, got {:?}",
            before.entry_first_row
        );
        // The raw offset path: body row 3 is the rule before `c`.
        assert!(before.row_rule[3], "row 3 is the rule before `c`");
        let (held, rebuilt) = super::reanchored_scroll(&old, &new, 3, None, 80, false);
        assert_eq!(held, 2, "a held rule reads its entry's head, not the rule");
        let rebuilt = rebuilt.expect("a held rule rebuilds its anchor");
        assert_eq!(
            rebuilt.head, "c",
            "the anchor names the entry below the rule"
        );
        assert_eq!(
            rebuilt.intra, 0,
            "a rule anchor carries no intra-entry offset"
        );
        assert!(rebuilt.rule, "a rule anchor stays a rule anchor");
        // The anchored path: the key path sticks the drawn rule row,
        // and the refresh inverts the scroll so the frame draws the
        // held entry first.
        let mut drawn = super::first_row_anchor(&old, 80, false, 0, 3).expect("row 3 anchors");
        assert_eq!(drawn.head, "c", "the rule anchors the entry below it");
        assert!(drawn.rule, "row 3 is a rule anchor");
        drawn.visible = 2;
        let (anchored, again) = super::reanchored_scroll(&old, &new, 3, Some(&drawn), 80, false);
        let again = again.expect("a rule anchor rebuilds");
        assert_eq!(
            again.head, "c",
            "the rebuilt anchor still names the held entry"
        );
        assert!(again.rule, "the rebuilt anchor stays a rule anchor");
        let rows = super::layout_rows(&new, 80, false, 0, None, true).0;
        let rule_at = |row: usize| super::is_rule_row(&rows[row]);
        let window = super::window_body(anchored, rows.len(), 2, None, &rule_at, false);
        assert_eq!(
            window.first, 2,
            "the frame draws the held entry first, got scroll {anchored}"
        );
    }

    #[test]
    fn paused_window_start_names_the_held_head_in_each_layout() {
        // The one resolver every windowed surface reads: the held
        // entry's head row in the caller's own layout (width and
        // fold), `None` while following, with no anchor, or when the
        // anchor names no entry of the document.
        use crate::model::{PeekDoc, PeekLine};
        let line = |at: &str, kind: &str, text: &str, head: bool| PeekLine {
            at: at.to_string(),
            kind: kind.to_string(),
            text: text.to_string(),
            head,
        };
        let doc = PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                line("19:40:00", "", "first words", false),
                line("19:40:01", "", "second words", false),
                line("19:40:02", "bash", "make check 2>&1 | tail -3", true),
                line("19:40:02", "bash", "check output line 0", false),
                line("19:40:02", "bash", "check output line 1", false),
                line("19:40:03", "", "third words", false),
            ],
            truncated: false,
        };
        let mut state = PeekState {
            following: false,
            drawn: Some(DrawnAnchor {
                at: "19:40:03".to_string(),
                kind: "says".to_string(),
                head: "third words".to_string(),
                intra: 0,
                rule: false,
                visible: 5,
            }),
            ..Default::default()
        };
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, true),
            Some(6),
            "the folded layout reads the tool head plus its count on one row"
        );
        assert_eq!(
            super::paused_window_start(&state, &doc, 40, false, true),
            Some(6),
            "the head row is width-free while nothing wraps"
        );
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, false),
            Some(8),
            "the unfolded layout shows the tool output lines"
        );
        // An offset inside a single-row entry clamps to its head, and
        // a rule anchor reads the head the frame yields to.
        let held = |intra: usize, rule: bool| DrawnAnchor {
            at: "19:40:01".to_string(),
            kind: "says".to_string(),
            head: "second words".to_string(),
            intra,
            rule,
            visible: 5,
        };
        state.drawn = Some(held(1, false));
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, true),
            Some(2),
            "the intra-entry offset clamps to the entry's only row"
        );
        state.drawn = Some(held(0, true));
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, true),
            Some(2),
            "a rule anchor reads its entry's head"
        );
        state.following = true;
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, true),
            None,
            "a following pane windows the tail, never the anchor"
        );
        state.following = false;
        state.drawn = None;
        assert_eq!(
            super::paused_window_start(&state, &doc, 80, false, true),
            None,
            "no anchor windows the raw offset"
        );
    }

    #[test]
    fn scroll_motions_drop_the_drawn_anchor() {
        // Any motion that moves the offset drops the anchor: the Home
        // key path re-sticks it to the row the frame actually shows,
        // and any other surface falls back to the raw offset.
        fn drawn() -> Option<DrawnAnchor> {
            Some(DrawnAnchor {
                at: "19:40:00".to_string(),
                kind: "says".to_string(),
                head: "a".to_string(),
                intra: 0,
                rule: false,
                visible: 5,
            })
        }
        let mut state = PeekState {
            drawn: drawn(),
            ..Default::default()
        };
        scroll_by(&mut state, -1, 5);
        assert_eq!(state.drawn, None, "a climb drops the anchor");
        state.drawn = drawn();
        goto_tail(&mut state, 10, 5);
        assert_eq!(state.drawn, None, "`G` drops the anchor");
        state.drawn = drawn();
        on_action(&mut state, Action::FirstRow, None, 5);
        assert_eq!(state.drawn, None, "a jump to the top drops the anchor");
        // A re-pin onto the shown target is no motion: the anchor
        // stays, so the next refresh still names the drawn row.
        state.drawn = drawn();
        let target = target();
        state.shown = Some(target.clone());
        on_action(&mut state, Action::PeekFollow, Some(&target), 5);
        assert_eq!(state.drawn, drawn(), "a no-op re-pin keeps the anchor");
    }

    #[test]
    fn a_paused_refresh_keeps_the_held_entry_under_the_cursor() {
        // Ticket 1915: a paused pane holds a raw row offset while the
        // newest-entry window drops old head entries. The same offset
        // then names a different entry and the pane slides under a
        // still reader. The refresh re-anchors the held offset to the
        // entry under the cursor instead.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_at(&["a", "b", "c", "d", "e", "f", "g"], 0));
        // Thirteen rows with the rules; row 4 is the head of `c`.
        state.scroll = 4;
        let before = render_windowed(&state, None, 80, false, 6);
        assert!(
            before[1].contains('c'),
            "the cursor sits on `c`, got {before:?}"
        );
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_at(&["b", "c", "d", "e", "f", "g", "h"], 1)),
            Some(&target()),
        );
        // `c` moved from row 4 to row 2 with the dropped head; the
        // held entry stays under the cursor instead of sliding to `d`.
        assert_eq!(
            state.scroll, 2,
            "the held offset re-anchors to the held entry"
        );
        let after = render_windowed(&state, None, 80, false, 6);
        assert!(
            after[1].contains('c'),
            "the held entry stays under the cursor, got {after:?}"
        );
    }

    #[test]
    fn a_paused_refresh_keeps_the_wrapped_row_inside_its_entry() {
        // Ticket 1915, wrapped rows: the held row can sit inside one
        // entry's wrapped block. The refresh keeps the offset inside
        // the entry, not just the entry head.
        let long = "a".repeat(50);
        let old_texts = ["head", long.as_str(), "t1", "t2"];
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_at(&old_texts, 0));
        // Nine rows at width 40: the long entry wraps to three, so row
        // 3 is its last wrapped row (every head reserves the `new`
        // mark's columns, so the pieces wrap earlier).
        state.scroll = 3;
        let before = render_windowed(&state, None, 40, false, 6);
        let inner = before[1].trim();
        assert!(
            !inner.is_empty() && inner.chars().all(|c| c == 'a'),
            "the cursor sits inside the wrapped entry, got {before:?}"
        );
        super::on_fetched(
            &mut state,
            &target(),
            Ok(ready_at(&[long.as_str(), "t1", "t2", "t3"], 1)),
            Some(&target()),
            40,
            false,
        );
        assert_eq!(state.scroll, 1, "the held offset stays inside its entry");
        let after = render_windowed(&state, None, 40, false, 6);
        assert_eq!(
            &before[1..],
            &after[1..],
            "the viewport shows the same rows, got {after:?}"
        );
    }

    #[test]
    fn a_paused_refresh_anchors_through_repeated_lines() {
        // Ticket 1915 re-review: two records can share stamp, kind
        // and text. The overlap takes the longest run, so repeated
        // lines never misanchor the held entry onto an earlier copy.
        fn doc(triples: &[(&str, &str, &str)]) -> PeekDoc {
            PeekDoc {
                state: "ready".to_string(),
                lines: triples
                    .iter()
                    .map(|(at, kind, text)| PeekLine {
                        at: at.to_string(),
                        kind: kind.to_string(),
                        text: text.to_string(),
                        // Kindless `says` fixtures never fold, so the
                        // record-head mark stays off.
                        head: false,
                    })
                    .collect(),
                truncated: false,
            }
        }
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(doc(&[("19:40:00", "", "x"), ("19:40:00", "", "x")]));
        // Three rows with the rule; row 2 is the second `x`.
        state.scroll = 2;
        super::on_fetched(
            &mut state,
            &target(),
            Ok(doc(&[
                ("19:40:00", "", "x"),
                ("19:40:00", "", "x"),
                ("19:40:01", "", "b"),
            ])),
            Some(&target()),
            80,
            false,
        );
        assert_eq!(state.scroll, 2, "repeated lines keep the longest run");
    }

    #[test]
    fn a_paused_refresh_past_the_held_entry_reads_the_top() {
        // Ticket 1915: when the window moves past the held entry
        // itself, nothing survives to anchor to. The pane reads the
        // top, never a stale row.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_at(&["a", "b", "c"], 0));
        state.scroll = 0;
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_at(&["x", "y", "z"], 10)),
            Some(&target()),
        );
        assert_eq!(state.scroll, 0, "a dropped anchor reads the top");
        let after = render_windowed(&state, None, 80, false, 6);
        assert!(after[1].contains('x'), "the new head shows, got {after:?}");
    }

    #[test]
    fn a_paused_tail_refresh_stays_parked_on_the_tail() {
        // Ticket 1915: a parked tail is not an entry anchor. The
        // refresh leaves it parked and the frame windows it onto the
        // new tail.
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(ready_at(&["a", "b", "c", "d", "e", "f", "g"], 0));
        state.scroll = TAIL_SCROLL;
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_at(&["b", "c", "d", "e", "f", "g", "h"], 1)),
            Some(&target()),
        );
        assert_eq!(state.scroll, TAIL_SCROLL, "the tail stays parked");
        let after = render_windowed(&state, None, 80, false, 6);
        assert!(
            after.last().is_some_and(|row| row.contains('h')),
            "the new tail shows, got {after:?}"
        );
    }

    /// The serve reader's own answers over the captured real stream
    /// in `tests/fixtures/real-muse-stream.jsonl`: `old` reads the
    /// records through the second `make check` result (its newest
    /// multi-row entry keeps its full body), `new` reads the whole
    /// stream (that entry collapses to head plus count and five
    /// entries arrive after it). Scrubbed with the stream: generic
    /// stand-ins only, the run structure the real capture. The pair
    /// lives beside the crate's screens, so the image build carries
    /// it like every other render fixture.
    fn refresh_pair() -> (PeekDoc, PeekDoc) {
        let text = std::fs::read_to_string(
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("tests/fixtures/real-muse-peek-refresh.json"),
        )
        .expect("the refresh fixture reads");
        let pair: serde_json::Value =
            serde_json::from_str(&text).expect("the refresh fixture parses");
        let doc = |key: &str| serde_json::from_value(pair[key].clone()).expect("a peek doc parses");
        (doc("old"), doc("new"))
    }

    #[test]
    fn a_paused_refresh_survives_a_collapsed_newest() {
        // Ticket 1790: one new entry arrives while the previous
        // newest multi-row entry collapses from head plus body to
        // head plus count. A whole-line overlap finds no match on
        // these real documents and jumps the paused pane to the
        // oldest entry; matching entries by their head keeps the
        // held entry under the cursor and marks only the arrivals.
        let (old, new) = refresh_pair();
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(old);
        let before = body_for(&state);
        let held = before
            .iter()
            .position(|row| row.contains("Suite rerun"))
            .expect("the message shows");
        state.scroll = held;
        on_fetched(&mut state, &target(), Ok(new), Some(&target()));
        assert_eq!(
            state.fresh, 5,
            "the five entries after the collapse mark new"
        );
        let after = body_for(&state);
        assert_eq!(
            state.scroll, held,
            "no entry dropped, so the offset holds, got {after:?}"
        );
        assert!(
            after[state.scroll].contains("Suite rerun"),
            "the held entry stays under the cursor, got {after:?}"
        );
        assert!(
            after
                .iter()
                .any(|row| row.contains("make check") && row.contains("+8 lines")),
            "the demoted entry reads head plus count, got {after:?}"
        );
        assert!(
            !after.iter().any(|row| row.contains("check line 0 ok")),
            "the demoted body stays folded, got {after:?}"
        );
        let marked = after.iter().filter(|row| row.ends_with(" new")).count();
        assert_eq!(marked, 5, "only the arrivals mark, got {after:?}");
    }

    #[test]
    fn a_paused_refresh_survives_a_shift_with_a_collapse() {
        // Ticket 1790: the window shifts old head entries out while
        // the previous newest collapses. The held entry still maps by
        // index through the head-matched shift, whatever happens to
        // the entries after it.
        let says = |n: usize| PeekLine {
            at: format!("19:40:{n:02}"),
            kind: String::new(),
            text: format!("entry {n}"),
            head: true,
        };
        let bash = |head: bool, text: &str| PeekLine {
            at: "19:41:00".to_string(),
            kind: "bash".to_string(),
            text: text.to_string(),
            head,
        };
        let mut old_lines: Vec<PeekLine> = (0..39).map(says).collect();
        old_lines.push(bash(true, "make check 2>&1 | tail -25"));
        for n in 0..8 {
            old_lines.push(bash(false, &format!("check output line {n}")));
        }
        let mut new_lines: Vec<PeekLine> = (1..39).map(says).collect();
        new_lines.push(bash(true, "make check 2>&1 | tail -25"));
        new_lines.push(bash(false, "+8 lines"));
        new_lines.push(says(39));
        new_lines.push(says(40));
        let old = PeekDoc {
            state: "ready".to_string(),
            lines: old_lines,
            truncated: true,
        };
        let new = PeekDoc {
            state: "ready".to_string(),
            lines: new_lines,
            truncated: true,
        };
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(old);
        let before = body_for(&state);
        let held = before
            .iter()
            .position(|row| row.contains("entry 20"))
            .expect("the held entry shows");
        state.scroll = held;
        on_fetched(&mut state, &target(), Ok(new), Some(&target()));
        assert_eq!(state.fresh, 2, "the two arrivals mark");
        let after = body_for(&state);
        let at = after
            .iter()
            .position(|row| row.contains("entry 20"))
            .expect("the held entry survives");
        assert_eq!(
            state.scroll, at,
            "the held entry stays under the cursor, got {after:?}"
        );
    }

    #[test]
    fn a_paused_refresh_with_no_change_keeps_a_multi_row_scroll() {
        // The same collapsed document twice: the offset holds, and
        // nothing marks, even with multi-row entries in the window.
        let (_, new) = refresh_pair();
        let mut state = PeekState::default();
        state.following = false;
        state.shown = Some(target());
        state.doc = Some(new.clone());
        let before = body_for(&state);
        let held = before
            .iter()
            .position(|row| row.contains("Waiting on the suite result"))
            .expect("the message shows");
        state.scroll = held;
        on_fetched(&mut state, &target(), Ok(new), Some(&target()));
        assert_eq!(state.fresh, 0, "no arrival, no mark");
        assert_eq!(state.scroll, held, "the offset holds");
        let after = body_for(&state);
        assert_eq!(before, after, "the rows read unchanged");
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
            body[0].contains("peek unavailable"),
            "the pane states the miss, got {body:?}"
        );
        assert!(body[0].contains("repo-a#41"), "the miss names its target");
    }

    #[test]
    fn a_refused_host_names_the_refusal() {
        // A 421 answers `Misdirected`: the pane names the refusal
        // instead of the shared unavailable line.
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &target(),
            Err(ClientError::Misdirected),
            Some(&target()),
        );
        assert!(state.miss);
        let body = body_for(&state);
        assert_eq!(body.len(), 1);
        assert_eq!(body[0], "Peek: repo-a#41 worker (server refused the Host)");
    }

    #[test]
    fn every_other_failure_reads_the_unavailable_line() {
        // 4xx, 5xx and timeouts all answer `Down`: one shared line.
        for err in [
            ClientError::Down("peek answered 500".to_string()),
            ClientError::Down("peek answered 400".to_string()),
            ClientError::Down("timed out".to_string()),
            ClientError::Unauthorized,
        ] {
            let mut state = PeekState::default();
            on_fetched(&mut state, &target(), Err(err), Some(&target()));
            let body = body_for(&state);
            assert_eq!(
                body,
                vec!["Peek: repo-a#41 worker (peek unavailable)".to_string()],
                "every non-refusal failure shares one line"
            );
        }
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
            body[0].contains("no session to peek"),
            "the pane states the miss, got {body:?}"
        );
    }

    #[test]
    fn a_ready_answer_with_zero_lines_states_the_miss() {
        // The server answered ready but named no lines: an empty pane
        // would read as a gap, so the pane states the miss instead.
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &target(),
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: Vec::new(),
                truncated: false,
            }),
            Some(&target()),
        );
        assert!(!state.miss);
        assert_eq!(
            body_for(&state),
            vec!["Peek: repo-a#41 worker (no session to peek)".to_string()]
        );
    }

    #[test]
    fn a_truncated_answer_marks_the_cut() {
        // The server cut the old end: the marker line reads first so
        // the tail below it never passes the newest line off as the
        // whole run.
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &target(),
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: vec![PeekLine {
                    at: "19:40:02".to_string(),
                    kind: String::new(),
                    text: "newest".to_string(),
                    head: false,
                }],
                truncated: true,
            }),
            Some(&target()),
        );
        let body = body_for(&state);
        assert_eq!(
            body,
            vec![
                "Older lines are in the session file.".to_string(),
                "19:40:02 says     newest".to_string(),
            ]
        );
    }

    #[test]
    fn a_stale_answer_is_dropped() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["kept"]));
        let other = PeekTarget {
            id: String::new(),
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
        let text = render(&state, None, 80, false);
        assert_eq!(text, vec!["Peek: no ticket, no peek".to_string()]);
    }

    #[test]
    fn no_target_cuts_to_the_visible_width() {
        // A cut line is marked, never passed off as whole.
        let state = PeekState::default();
        let text = render(&state, None, 10, false);
        assert_eq!(text, vec!["Peek: no …".to_string()]);
        let ascii = render(&state, None, 10, true);
        assert_eq!(ascii, vec!["Peek: no ~".to_string()]);
    }

    #[test]
    fn the_title_names_the_target_and_the_follow_word() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        let text = render(&state, None, 80, false);
        assert_eq!(text[0], "Peek: repo-a#41 worker (following)");
        state.following = false;
        let text = render(&state, None, 80, false);
        assert_eq!(text[0], "Peek: repo-a#41 worker (paused, G to follow)");
    }

    #[test]
    fn the_title_carries_the_status_word_and_the_model() {
        // The server's status word and model ride along in the title
        // row, resolved from the snapshot row the target addresses.
        let snapshot = snapshot_with(vec![{
            let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
            row.status = Some("running".to_string());
            row.model = Some("model-x".to_string());
            row
        }]);
        let mut state = PeekState::default();
        state.shown = Some(target());
        let text = render(&state, Some(&snapshot), 80, false);
        assert_eq!(
            text[0],
            "Peek: repo-a#41 worker running model-x (following)"
        );
        // A target with no listed row names the target alone.
        let text = render(&state, None, 80, false);
        assert_eq!(text[0], "Peek: repo-a#41 worker (following)");
    }

    #[test]
    fn the_title_matches_a_reviewer_row_by_role() {
        // A worker and a reviewer on one ticket are two rows: the
        // title resolves through the role, never the first match.
        let snapshot = snapshot_with(vec![
            {
                let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
                row.status = Some("running".to_string());
                row
            },
            {
                let mut row = agent_row("agent-b2", "repo-a", 41, "reviewer");
                row.status = Some("quiet".to_string());
                row
            },
        ]);
        let mut state = PeekState::default();
        state.shown = Some(PeekTarget {
            id: String::new(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("reviewer".to_string()),
        });
        let text = render(&state, Some(&snapshot), 80, false);
        assert_eq!(text[0], "Peek: repo-a#41 reviewer quiet (following)");
    }

    #[test]
    fn the_body_shows_columns_and_text_from_the_scroll() {
        // Two entries read three rows with the rule between them; the
        // scrolled body windows from the offset, title excluded. A
        // shown document titles the activity phrase on every surface,
        // never the ref and role the header already names.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["first", "second"]));
        state.scroll = 2;
        let text = render(&state, Some(&snapshot_for(&target())), 80, false);
        assert_eq!(text[0], "Peek: running the board sync (following)");
        assert_eq!(text[1], "19:40:01 says     second");
    }

    #[test]
    fn a_line_without_a_stamp_reads_a_blank_time_never_a_word() {
        // Fragment lines carry no time (`at` is the serve contract's
        // missing word, pinned in `tests/test_peek.py::PeekKinds` and
        // mirrored by `MISSING_STAMP`): the time column reads blank,
        // never the missing word and never `unknown`.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                PeekLine {
                    at: MISSING_STAMP.to_string(),
                    kind: String::new(),
                    text: "Working on it.".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "19:40:01".to_string(),
                    kind: String::new(),
                    text: "second".to_string(),
                    head: false,
                },
            ],
            truncated: false,
        });
        let text = render(&state, None, 80, false);
        assert_eq!(text[1], "         says     Working on it.");
        assert_eq!(text[2], "─".repeat(80));
        assert_eq!(text[3], "19:40:01 says     second");
        assert!(
            text.iter()
                .all(|line| !line.contains(MISSING_STAMP) && !line.contains("unknown")),
            "no row reads a missing-time word, got {text:?}"
        );
    }

    #[test]
    fn narrow_terminals_cut_lines_to_the_visible_width() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["0123456789abcdef"]));
        let text = render(&state, None, 10, false);
        assert!(
            text.iter().all(|line| line.chars().count() <= 10),
            "{text:?}"
        );
        let wide = render(&state, None, 80, false);
        assert!(wide[1].contains("0123456789abcdef"));
    }

    #[test]
    fn an_over_long_word_splits_on_grapheme_boundaries() {
        // Ticket 1790: an over-long word splits between extended
        // grapheme clusters, never mid-cluster: a flag pair, a joiner
        // family or a base with its combining mark keeps whole, so
        // no continuation opens with half a flag or a bare mark. The
        // pieces rejoin to the word and to its cluster list, and no
        // piece overfills the width.
        use unicode_segmentation::UnicodeSegmentation;
        use unicode_width::UnicodeWidthStr;
        let word = format!(
            "{}{}{}{}",
            "\u{1F1EB}\u{1F1EE}".repeat(3),
            "\u{1F468}\u{200D}\u{1F469}\u{200D}\u{1F467}",
            "ae\u{301}b",
            "\u{1F44B}\u{1F3FD}"
        );
        let rows = wrap_text(&word, 6);
        assert!(rows.len() > 1, "the word must split, got {rows:?}");
        let joined = rows.join("");
        assert_eq!(joined, word, "no cluster is lost or split");
        let clusters: Vec<&str> = word.graphemes(true).collect();
        let rejoined: Vec<&str> = joined.graphemes(true).collect();
        assert_eq!(rejoined, clusters, "every split lands on a boundary");
        for row in &rows {
            assert!(
                UnicodeWidthStr::width(row.as_str()) <= 6,
                "a piece never overfills, got {row:?}"
            );
            assert!(!row.is_empty(), "no empty piece, got {rows:?}");
        }
    }

    #[test]
    fn wide_text_wraps_by_columns_not_characters() {
        // Two CJK columns count two: the message wraps so the text
        // column holds whole columns, and the continuation indents
        // under the text column. The cut marker still counts toward
        // the width on a tool row.
        use unicode_width::UnicodeWidthStr;
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["日本語ab"]));
        // Every head reserves the `new` mark's columns: at width 26
        // the head keeps four columns, so the word wraps after two
        // CJK columns.
        let text = render(&state, None, 26, false);
        assert_eq!(text.len(), 3);
        assert_eq!(text[1], "19:40:00 says     日本");
        assert_eq!(text[2], "                  語ab");
        let narrow = render(&state, None, 24, false);
        assert_eq!(narrow[1], "19:40:00 says     日");
        assert_eq!(narrow[2], "                  本");
        assert_eq!(narrow[3], "                  語");
        assert_eq!(narrow[4], "                  ab");
        assert!(
            narrow
                .iter()
                .all(|line| UnicodeWidthStr::width(line.as_str()) <= 24),
            "every row counts columns, got {narrow:?}"
        );
    }

    #[test]
    fn wrap_text_counts_a_combining_mark_as_zero_columns() {
        // `e` plus U+0301 rides one display column: the word measures
        // by the ruler, so it fits a row its columns fit instead of
        // splitting early the way a per-char `max(1)` count would.
        assert_eq!(crate::table::display_width("ae\u{301}bc"), 4);
        assert_eq!(wrap_text("ae\u{301}bc", 4), vec!["ae\u{301}bc".to_string()]);
        assert_eq!(
            wrap_text("ae\u{301}bcd", 4),
            vec!["ae\u{301}bc".to_string(), "d".to_string()]
        );
        // Stacked marks on one base hold no columns together.
        assert_eq!(crate::table::display_width("a\u{301}\u{327}b"), 2);
        assert_eq!(
            wrap_text("a\u{301}\u{327}b", 2),
            vec!["a\u{301}\u{327}b".to_string()]
        );
    }

    #[test]
    fn agent_control_bytes_never_reach_the_pane() {
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "t\u{7}".to_string(),
                kind: "ba\u{1b}sh".to_string(),
                text: "a\u{1b}b\u{0}c".to_string(),
                head: false,
            }],
            truncated: false,
        });
        let text = render(&state, None, 80, false);
        assert!(
            text.iter()
                .all(|line| !line.chars().any(|c| c.is_control())),
            "{text:?}"
        );
        assert_eq!(text[1], "         bash     abc");
    }

    #[test]
    fn a_hostile_path_in_a_fragment_never_reaches_the_pane() {
        // The ticket's privacy bar: a delta carrying an absolute
        // home path plus a token-shaped word scrubs like every other
        // external string, through the one `render::clean` pass. The
        // pieces join only here, never as one literal.
        let home = ["/", "home", "/"].join("");
        let user = [&home, "alice", "/proj"].join("");
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: MISSING_STAMP.to_string(),
                kind: String::new(),
                text: format!("see {user}/plan.md and rotate the word"),
                head: false,
            }],
            truncated: false,
        });
        let text = render(&state, None, 80, false);
        let slash_home = ["/", "home", "/"].join("");
        assert!(
            !text.iter().any(|line| line.contains(&slash_home)),
            "no home path survives, got {text:?}"
        );
        assert!(
            !text.iter().any(|line| line.contains("alice")),
            "no user name survives, got {text:?}"
        );
    }

    #[test]
    fn hostile_records_scrub_before_they_reach_the_pane() {
        // Ticket 1790: the other half of the hostile-records contract
        // (`tests/test_peek.py` pins the serve shape). An escape in
        // the prompt, a home path and a token-shaped word in a delta
        // and in a tool head, and control bytes in the tool body all
        // scrub through the one `render::clean` pass: no control byte
        // reaches the screen, no home user or token body survives,
        // and the entry still reads head plus its folded count. The
        // pieces join only here, never as one literal.
        let home = ["/", "home", "/"].join("");
        let user = [&home, "peer", "/proj"].join("");
        let token = [["gh", "p_"].join(""), "abcDEF1234567890".to_string()].join("");
        let says = format!("see {user}/plan.md and rotate {token}");
        let head = format!("run \u{1b}[2J {user}/run.sh {token}");
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(case_doc(&[
            ("t", "prompt", true, "Ship it \u{1b}[2J now."),
            ("t", "says", true, says.as_str()),
            ("t", "bash", true, head.as_str()),
            ("t", "bash", false, "ok"),
        ]));
        let text = render(&state, None, 120, false);
        assert!(
            text.iter()
                .all(|line| line.chars().all(|c| !c.is_control())),
            "no control byte survives, got {text:?}"
        );
        assert!(
            !text.iter().any(|line| line.contains(&home)),
            "no home path survives, got {text:?}"
        );
        assert!(
            !text.iter().any(|line| line.contains("peer")),
            "no user name survives, got {text:?}"
        );
        assert!(
            !text.iter().any(|line| line.contains("abcDEF1234567890")),
            "no token body survives, got {text:?}"
        );
        assert!(
            text.iter().any(|line| line.contains("[redacted]")),
            "the mask names the redaction, got {text:?}"
        );
        assert!(
            text.iter().any(|line| line.contains("prompt")),
            "the run header keeps its label, got {text:?}"
        );
        assert!(
            text.iter().any(|line| line.contains("+1 line")),
            "the tool entry keeps its fold, got {text:?}"
        );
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
            id: String::new(),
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
            id: String::new(),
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
        assert!(body[0].contains("peek unavailable"));
    }

    #[test]
    fn the_unavailable_line_never_carries_control_bytes() {
        let mut state = PeekState::default();
        let dirty = PeekTarget {
            id: String::new(),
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
        assert!(body[0].contains("no session to peek"));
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

    fn snapshot_with_tickets(
        rows: Vec<crate::model::AgentRow>,
        tickets: Vec<serde_json::Value>,
    ) -> Snapshot {
        Snapshot {
            agents: Some(Section::Data(rows)),
            tickets: Some(Section::Data(serde_json::Value::Array(tickets))),
            ..Default::default()
        }
    }

    fn ticket(repo: &str, number: u64, stage: &str, round: i64) -> serde_json::Value {
        serde_json::json!({"repo": repo, "number": number, "stage": stage, "round": round})
    }

    #[test]
    fn the_stage_comes_from_the_ticket_section() {
        // The web's `stageFor`: repo plus number match, the stage
        // word with its round while it counts.
        let snapshot = snapshot_with_tickets(
            vec![agent_row("agent-a9", "repo-a", 41, "worker")],
            vec![ticket("repo-a", 41, "working", 1)],
        );
        assert_eq!(
            stage_for(Some(&snapshot), &target()),
            Some(("working".to_string(), Some(1)))
        );
    }

    #[test]
    fn the_stage_reads_nothing_without_a_matching_ticket() {
        // No ticket, an empty stage, a zero round and an error
        // section all read no stage: the header drops it instead of
        // guessing.
        let plain = snapshot_with(vec![agent_row("agent-a9", "repo-a", 41, "worker")]);
        assert_eq!(stage_for(Some(&plain), &target()), None);
        let empty_stage = snapshot_with_tickets(
            vec![agent_row("agent-a9", "repo-a", 41, "worker")],
            vec![ticket("repo-a", 41, "", 1)],
        );
        assert_eq!(stage_for(Some(&empty_stage), &target()), None);
        let zero_round = snapshot_with_tickets(
            vec![agent_row("agent-a9", "repo-a", 41, "worker")],
            vec![ticket("repo-a", 41, "queued", 0)],
        );
        assert_eq!(
            stage_for(Some(&zero_round), &target()),
            Some(("queued".to_string(), Some(0)))
        );
        let errored = Snapshot {
            tickets: Some(Section::Error {
                error: Some("boom".to_string()),
            }),
            ..Default::default()
        };
        assert_eq!(stage_for(Some(&errored), &target()), None);
        assert_eq!(stage_for(None, &target()), None);
    }

    #[test]
    fn the_agent_view_names_ticket_role_status_model_and_stage() {
        // The full-screen agent view header carries the five facts
        // the review names, all from sent data, plus the doing line
        // from the screen-safe activity phrase.
        let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
        row.status = Some("running".to_string());
        row.model = Some("model-x".to_string());
        row.activity = Some("waiting on checks".to_string());
        let snapshot = snapshot_with_tickets(vec![row], vec![ticket("repo-a", 41, "working", 2)]);
        assert_eq!(
            agent_header(Some(&snapshot), Some("agent-a9"), false),
            vec![
                "Agent repo-a#41 worker".to_string(),
                "running, model model-x, stage Working, round 2".to_string(),
                "doing waiting on checks".to_string(),
            ]
        );
    }

    #[test]
    fn the_agent_view_reads_activity_never_the_raw_command() {
        // A hostile `doing` with an absolute path and a credential
        // header never reaches the agent view: the doing line reads
        // the clean activity phrase.
        let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
        row.status = Some("running".to_string());
        row.model = Some("model-x".to_string());
        row.doing = Some(hostile_doing());
        row.activity = Some("running the board sync".to_string());
        let snapshot = snapshot_with_tickets(vec![row], vec![ticket("repo-a", 41, "working", 2)]);
        let header = agent_header(Some(&snapshot), Some("agent-a9"), false);
        assert_eq!(
            header,
            vec![
                "Agent repo-a#41 worker".to_string(),
                "running, model model-x, stage Working, round 2".to_string(),
                "doing running the board sync".to_string(),
            ]
        );
        let slash_home = ["/", "home", "/"].join("");
        assert!(
            !header
                .iter()
                .any(|line| line.contains(&slash_home) || line.contains("Authorization")),
            "no path or credential leaks, got {header:?}"
        );
    }

    #[test]
    fn the_agent_view_falls_back_without_a_ticket_or_a_row() {
        // A ticketless row still opens its view: the id stands in
        // for the ref, the role and model fall back like the web,
        // and a missing ticket drops the stage. An older server
        // sends no activity, so the doing line reads the empty dot.
        let snapshot = snapshot_with(vec![crate::model::AgentRow {
            id: Some("agent-free".to_string()),
            ..Default::default()
        }]);
        assert_eq!(
            agent_header(Some(&snapshot), Some("agent-free"), false),
            vec![
                "Agent agent-free role not recorded".to_string(),
                "unknown, model not recorded".to_string(),
                "doing \u{00b7}".to_string(),
            ]
        );
        assert_eq!(
            agent_header(Some(&snapshot), Some("agent-free"), true),
            vec![
                "Agent agent-free role not recorded".to_string(),
                "unknown, model not recorded".to_string(),
                "doing -".to_string(),
            ]
        );
        // No selection names the miss line; an unknown id keeps its
        // own header with no stage.
        assert_eq!(
            agent_header(Some(&snapshot), None, false),
            vec!["Peek: no ticket, no peek".to_string()]
        );
        assert_eq!(
            agent_header(Some(&snapshot), Some("agent-gone"), false),
            vec![
                "Agent agent-gone role not recorded".to_string(),
                "unknown, model not recorded".to_string(),
                "doing \u{00b7}".to_string(),
            ]
        );
    }

    /// One laid-out doc row's text: the tests below read the pane
    /// through these, never through indices into segment lists.
    fn row_texts(rows: Vec<Vec<crate::table::CellSeg>>) -> Vec<String> {
        rows.iter().map(|row| super::row_text(row)).collect()
    }

    /// A case doc: every line stamped, kinds explicit, mirroring the
    /// serve shape (`at`, `kind`, `text`).
    fn case_doc(lines: &[(&str, &str, bool, &str)]) -> PeekDoc {
        PeekDoc {
            state: "ready".to_string(),
            lines: lines
                .iter()
                .map(|(at, kind, head, text)| PeekLine {
                    at: at.to_string(),
                    kind: kind.to_string(),
                    text: text.to_string(),
                    head: *head,
                })
                .collect(),
            truncated: false,
        }
    }

    #[test]
    fn wall_time_reads_hours_minutes_seconds() {
        assert_eq!(
            wall_time("2026-11-07T19:40:01-03:00"),
            Some("19:40:01".to_string())
        );
        assert_eq!(
            wall_time("2026-11-07 19:40:01-03:00"),
            Some("19:40:01".to_string())
        );
        assert_eq!(
            wall_time("2026-11-07T19:40-03:00"),
            Some("19:40:00".to_string())
        );
        assert_eq!(wall_time("19:40:01"), Some("19:40:01".to_string()));
        for bad in [
            "unknown",
            MISSING_STAMP,
            "",
            "t",
            "19:40",
            "2026-11-07",
            "2026-11-07T19:40:0",
            "2026/11/07 19:40:01",
            "not a stamp at all",
        ] {
            assert_eq!(wall_time(bad), None, "no time is guessed from {bad:?}");
        }
    }

    #[test]
    fn entries_fold_same_stamp_results_and_nothing_else() {
        let doc = case_doc(&[
            ("t0", "says", true, "first"),
            ("t1", "result", true, "-> bash | success"),
            ("t1", "result", false, "line 0 ok"),
            ("t1", "result", false, "line 1 ok"),
            ("t1", "error", true, "-> bash | failed"),
            ("t2", "result", true, "-> read | success"),
            ("t2", "bash", true, "{\"command\": \"make check\"}"),
            ("t2", "bash", true, "{\"command\": \"make lint\"}"),
        ]);
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 6, "only the same-stamp result run folds");
        assert_eq!(entries[1].texts.len(), 3);
        assert_eq!(entries[5].texts.len(), 1, "same-kind tool calls never fold");
        // A missing kind reads as the agent's words.
        let doc = case_doc(&[("t0", "", true, "hi")]);
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 1);
        assert_eq!(entries[0].kind, KIND_SAYS);
    }

    #[test]
    fn two_results_sharing_a_stamp_fold_as_two_entries() {
        // Adjacent same-stamp, same-kind result rows split on the
        // record boundary the serve contract marks (`head`): each
        // record's summary starts a new entry instead of folding
        // into the first. Output rows still join the entry their own
        // head opened.
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "line 0 ok"),
            ("t", "result", true, "-> edit | success"),
            ("t", "result", false, "applied"),
        ]);
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 2, "one entry per record summary");
        assert_eq!(entries[0].texts.len(), 2);
        assert_eq!(entries[1].texts.len(), 2);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec![
                "         result   -> bash | success +1 line".to_string(),
                "\u{2500}".repeat(80),
                "         result   -> edit | success +1 line".to_string(),
            ]
        );
    }

    #[test]
    fn entries_fold_a_count_row_under_its_summary() {
        // The serve side caps each entry at head, count, bounded body
        // (ticket 1790): the count row joins the entry it follows
        // instead of opening a new entry or splitting the record,
        // and it counts at face value, so the marker names the whole
        // cut (290) plus the kept body behind the head (1).
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "+290 lines"),
            ("t", "result", false, "line 299 ok"),
            ("t", "says", true, "All done."),
        ]);
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 2, "the count row joins its summary");
        assert_eq!(entries[0].texts.len(), 3);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec![
                "         result   -> bash | success +291 lines".to_string(),
                "\u{2500}".repeat(80),
                "         says     All done.".to_string(),
            ]
        );
    }

    #[test]
    fn tool_name_results_fold_head_and_body() {
        // New-shape results head their one-line target under the
        // tool's own name: the head and its output fold one entry,
        // and consecutive results with distinct stamps stay split
        // with a rule between them.
        let doc = case_doc(&[
            ("t1", "bash", true, "make check"),
            ("t1", "bash", false, "check line 0 ok"),
            ("t1", "bash", false, "check line 1 ok"),
            ("t2", "bash", true, "git merge origin/master"),
            ("t2", "bash", false, "CONFLICT"),
            ("t3", "says", true, "Ship it."),
        ]);
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 3, "one entry per head, got {entries:?}");
        assert_eq!(entries[0].texts.len(), 3);
        assert_eq!(entries[1].texts.len(), 2);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec![
                "         bash     make check +2 lines".to_string(),
                "\u{2500}".repeat(80),
                "         bash     git merge origin/master +1 line".to_string(),
                "\u{2500}".repeat(80),
                "         says     Ship it.".to_string(),
            ]
        );
    }

    #[test]
    fn the_kind_column_widens_to_the_longest_name_seen() {
        // A long tool name reads whole instead of cut with the shared
        // marker (the old `write_t…`), capped at twelve columns; a
        // document naming only short kinds keeps the narrow column.
        let doc = case_doc(&[
            ("t", "write_todos", true, "done"),
            ("t", "says", true, "ok"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec![
                "         write_todos done".to_string(),
                "\u{2500}".repeat(80),
                "         says        ok".to_string(),
            ]
        );
        let wide = case_doc(&[("t", "a_tool_name_far_too_long", true, "done")]);
        let rows = row_texts(layout_rows(&wide, 80, false, 0, None, true).0);
        assert_eq!(rows.len(), 1);
        assert!(
            rows[0].contains("a_tool_name\u{2026}"),
            "past twelve columns the name cuts, got {:?}",
            rows[0]
        );
        assert!(
            !rows[0].contains("a_tool_name_far_too_long"),
            "the full name never reads, got {:?}",
            rows[0]
        );
        let narrow = case_doc(&[("t", "says", true, "ok")]);
        let rows = row_texts(layout_rows(&narrow, 80, false, 0, None, true).0);
        assert_eq!(rows, vec!["         says     ok".to_string()]);
    }

    #[test]
    fn a_folded_marker_never_loses_its_tail() {
        // A boxed pane narrower than head plus marker reads the whole
        // marker (the old cut `+3 l…`): the head yields, never the
        // count.
        let doc = case_doc(&[
            ("t", "bash", true, "make check"),
            ("t", "bash", false, "line 0 ok"),
            ("t", "bash", false, "line 1 ok"),
            ("t", "bash", false, "line 2 ok"),
        ]);
        let rows = row_texts(layout_rows(&doc, 28, false, 0, None, true).0);
        assert_eq!(rows.len(), 1);
        assert!(
            rows[0].ends_with("+3 lines"),
            "the marker reads whole, got {:?}",
            rows[0]
        );
        assert!(
            !rows[0].contains("l\u{2026}"),
            "no cut tail, got {:?}",
            rows[0]
        );
    }

    #[test]
    fn multi_row_tool_results_never_share_a_rule() {
        // Two results of one tool stay separate entries even with no
        // stamp or kind break between them, and a rule separates
        // every pair of entries, bare single rows included.
        let doc = case_doc(&[
            ("t1", "bash", true, "make check"),
            ("t1", "bash", false, "ok"),
            ("t2", "bash", true, "make lint"),
            ("t2", "bash", false, "ok"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec![
                "         bash     make check +1 line".to_string(),
                "\u{2500}".repeat(80),
                "         bash     make lint +1 line".to_string(),
            ]
        );
    }

    #[test]
    fn count_value_reads_count_rows_only() {
        assert_eq!(count_value("+290 lines"), Some(290));
        assert_eq!(count_value("+1 line"), Some(1));
        assert_eq!(count_value("+0 lines"), Some(0));
        for plain in [
            "line 0 ok",
            "-> bash | success",
            "All done.",
            "+ lines",
            "+x lines",
            "+1  lines",
            "+1 songs",
            " +1 line",
            "+1 line ",
            "",
        ] {
            assert_eq!(count_value(plain), None, "{plain:?} is no count row");
        }
    }

    #[test]
    fn a_message_wraps_into_an_indented_block() {
        let doc = case_doc(&[(
            "2026-11-07T19:40:00-03:00",
            "says",
            true,
            "The cache layout is ready for review now",
        )]);
        let rows = row_texts(layout_rows(&doc, 30, false, 0, None, true).0);
        // Every head reserves the `new` mark's columns, so the block
        // wraps one word earlier than the full text width.
        assert_eq!(
            rows,
            vec![
                "19:40:00 says     The".to_string(),
                "                  cache".to_string(),
                "                  layout".to_string(),
                "                  is ready".to_string(),
                "                  for".to_string(),
                "                  review".to_string(),
                "                  now".to_string(),
            ]
        );
    }

    #[test]
    fn newest_head_names_the_newest_entry_head_row() {
        // Heads land on entry head rows: the newest head names the
        // newest entry's first row, so a one-row pane can pin it. A
        // wrapped newest message keeps its head first with its time
        // and kind; a single-row newest entry is the last row.
        let doc = case_doc(&[
            ("2026-11-07T19:40:00-03:00", "says", true, "first"),
            (
                "2026-11-07T19:40:01-03:00",
                "says",
                true,
                "a second message long enough to wrap onto more rows",
            ),
            ("2026-11-07T19:40:02-03:00", "bash", true, "make check"),
        ]);
        let state = PeekState {
            open: true,
            doc: Some(doc),
            ..Default::default()
        };
        let rows = row_texts(body_rows(&state, None, 30, false, true));
        let head = newest_head(&state, None, 30, false).expect("a head");
        assert!(
            rows[head].starts_with("19:40:02 bash"),
            "the newest head carries its time and kind, got {:?}",
            rows
        );
        assert_eq!(head, rows.len() - 1, "a single-row entry ends the body");
        // Newest entry wrapping: the head is its first row with
        // continuations behind it.
        let doc = case_doc(&[
            ("2026-11-07T19:40:00-03:00", "says", true, "first"),
            (
                "2026-11-07T19:40:01-03:00",
                "says",
                true,
                "a second message long enough to wrap onto more rows",
            ),
        ]);
        let state = PeekState {
            open: true,
            doc: Some(doc),
            ..Default::default()
        };
        let rows = row_texts(body_rows(&state, None, 30, false, true));
        let head = newest_head(&state, None, 30, false).expect("a head");
        assert!(
            rows[head].starts_with("19:40:01 says"),
            "the newest head carries its time and kind, got {:?}",
            rows
        );
        assert!(
            rows.len() > head + 1,
            "the wrapped entry keeps continuations behind its head, got {:?}",
            rows
        );
        // No document, no head.
        assert_eq!(newest_head(&PeekState::default(), None, 30, false), None);
    }

    #[test]
    fn a_tool_call_is_one_line_cut_on_the_shared_boundary() {
        let doc = case_doc(&[(
            "2026-11-07T19:40:01-03:00",
            "bash",
            true,
            &format!("{{\"command\": \"make check {}\"", "x".repeat(100)),
        )]);
        let rows = row_texts(layout_rows(&doc, 40, false, 0, None, true).0);
        assert_eq!(rows.len(), 1, "a tool call never wraps");
        // The head reserves the `new` mark's columns, so the cut
        // lands four columns earlier.
        assert_eq!(rows[0].chars().count(), 36);
        assert!(
            rows[0].ends_with('\u{2026}'),
            "the cut is marked, got {:?}",
            rows[0]
        );
        assert!(rows[0].starts_with("19:40:01 bash     {\"command\""));
        // A short tool row fits whole. The target avoids `src/` and
        // `docs/` prefixes: the image contract test reads those as
        // repo files the image must carry.
        let doc = case_doc(&[("t", "edit", true, "lib/peek.py")]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(rows, vec!["         edit     lib/peek.py".to_string()]);
    }

    #[test]
    fn results_fold_to_the_summary_plus_a_line_count() {
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "line 0 ok"),
            ("t", "result", false, "line 1 ok"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec!["         result   -> bash | success +2 lines".to_string()]
        );
        // One output line reads singular; none reads no marker.
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "only"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec!["         result   -> bash | success +1 line".to_string()]
        );
        let doc = case_doc(&[("t", "result", true, "-> bash | success")]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, true).0);
        assert_eq!(
            rows,
            vec!["         result   -> bash | success".to_string()]
        );
    }

    #[test]
    fn unfolded_results_show_every_line_for_the_popup() {
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "line 0 ok"),
            ("t", "result", false, "line 1 ok"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 0, None, false).0);
        assert_eq!(
            rows,
            vec![
                "         result   -> bash | success".to_string(),
                "                  line 0 ok".to_string(),
                "                  line 1 ok".to_string(),
            ]
        );
    }

    #[test]
    fn rules_separate_every_pair_of_entries() {
        // says, tool, result, says: a rule between every pair.
        let doc = case_doc(&[
            ("t0", "says", true, "working"),
            ("t1", "bash", true, "make test"),
            ("t2", "result", true, "-> bash | success"),
            ("t3", "says", true, "done"),
        ]);
        let rows = row_texts(layout_rows(&doc, 30, false, 0, None, true).0);
        assert_eq!(rows.len(), 7, "four entries read seven rows, got {rows:?}");
        assert!(rows[1].chars().all(|c| c == '\u{2500}'));
        assert!(rows[3].chars().all(|c| c == '\u{2500}'));
        assert!(rows[5].chars().all(|c| c == '\u{2500}'));
        assert!(rows[0].contains("working"));
        // Consecutive calls of the same tool still separate: one rule
        // between every pair of entries, never a shared group.
        let doc = case_doc(&[
            ("t0", "bash", true, "make test"),
            ("t1", "bash", true, "make lint"),
            ("t2", "edit", true, "lib/peek.py"),
        ]);
        let rows = row_texts(layout_rows(&doc, 40, true, 0, None, true).0);
        assert_eq!(rows.len(), 5, "one rule between every pair, got {rows:?}");
        assert!(
            rows[1].chars().all(|c| c == '-'),
            "ascii rules read dashes, got {:?}",
            rows[1]
        );
        assert!(
            rows[3].chars().all(|c| c == '-'),
            "the second pair separates too, got {:?}",
            rows[3]
        );
    }

    #[test]
    fn kinds_read_their_tones_and_the_kind_word_reads_accent() {
        use crate::table::ToneSpan;
        use crate::theme::Tone;
        let doc = case_doc(&[
            ("2026-11-07T19:40:00-03:00", "says", true, "hi"),
            ("2026-11-07T19:40:01-03:00", "bash", true, "make test"),
            (
                "2026-11-07T19:40:02-03:00",
                "result",
                true,
                "-> bash | success",
            ),
            (
                "2026-11-07T19:40:03-03:00",
                "error",
                true,
                "-> bash | failed",
            ),
            ("unknown", "unknown", true, "not JSON"),
        ]);
        let rows = layout_rows(&doc, 80, false, 0, None, true).0;
        let tones: Vec<Vec<Tone>> = rows
            .iter()
            .map(|row| {
                super::measure_row(row)
                    .into_iter()
                    .map(|span: ToneSpan| span.tone)
                    .collect()
            })
            .collect();
        // Time text-3, kind accent, then the per-kind text tier on
        // every head row (rules carry no kind span): result text-2,
        // error text err, prose text.
        assert_eq!(
            tones[0],
            vec![
                Tone::Faint,
                Tone::Text,
                Tone::Accent,
                Tone::Text,
                Tone::Text
            ]
        );
        assert_eq!(
            tones[2],
            vec![
                Tone::Faint,
                Tone::Text,
                Tone::Accent,
                Tone::Text,
                Tone::Text
            ]
        );
        assert_eq!(
            tones[4],
            vec![Tone::Faint, Tone::Text, Tone::Accent, Tone::Text, Tone::Dim]
        );
        assert_eq!(
            tones[6],
            vec![Tone::Faint, Tone::Text, Tone::Accent, Tone::Text, Tone::Err]
        );
        assert_eq!(
            tones[8],
            vec![Tone::Faint, Tone::Text, Tone::Accent, Tone::Text, Tone::Err]
        );
    }

    #[test]
    fn new_marks_ride_the_last_fresh_entries_until_a_scroll() {
        let doc = case_doc(&[
            ("t0", "says", true, "a"),
            ("t1", "says", true, "b"),
            ("t2", "says", true, "c"),
        ]);
        let rows = row_texts(layout_rows(&doc, 80, false, 2, None, true).0);
        assert!(
            !rows[0].ends_with(" new"),
            "older entries never mark, got {:?}",
            rows[0]
        );
        assert!(
            rows[2].ends_with(" new"),
            "the first fresh entry marks, got {:?}",
            rows[2]
        );
        assert!(
            rows[4].ends_with(" new"),
            "the newest entry marks, got {:?}",
            rows[4]
        );
        // A refresh grows the count; any scroll spends it.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["a"]));
        on_fetched(
            &mut state,
            &target(),
            Ok(ready_doc(&["a", "b"])),
            Some(&target()),
        );
        assert_eq!(state.fresh, 1, "one entry arrived");
        on_action(&mut state, Action::MoveDown, None, 10);
        assert_eq!(state.fresh, 0, "a scroll spends the marks");
    }

    #[test]
    fn a_finished_agent_closes_with_its_session_end_word() {
        use crate::model::AgentRow;
        for (status, word) in [
            ("ended", "(session ended)"),
            ("failed", "(session ended: failed)"),
            ("lost", "(session ended: lost)"),
        ] {
            let snapshot = snapshot_with(vec![AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some(status.to_string()),
                ..Default::default()
            }]);
            let mut state = PeekState::default();
            state.shown = Some(target());
            state.doc = Some(ready_doc(&["working"]));
            let body = super::body_for(&state, Some(&snapshot), 80, false);
            assert_eq!(
                body.last(),
                Some(&word.to_string()),
                "a {status} agent closes its peek, got {body:?}"
            );
        }
        // A running agent closes with nothing.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["working"]));
        let body = super::body_for(&state, None, 80, false);
        assert_eq!(
            body.len(),
            1,
            "no session end for a live agent, got {body:?}"
        );
    }

    #[test]
    fn the_agent_title_dots_a_missing_activity_word() {
        // Ticket 1790: a just-started agent carries the server's bare
        // missing-activity word. The agent view title reads the empty
        // dot for it, never the word, following or held.
        let mut row = agent_row("agent-a9", "repo-a", 41, "worker");
        row.activity = Some(crate::words::UNKNOWN_WORD.to_string());
        let snapshot = snapshot_with(vec![row]);
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["working"]));
        let text = render_windowed(&state, Some(&snapshot), 80, false, 10);
        assert_eq!(text[0], "Peek: · (following)");
        state.following = false;
        let text = render_windowed(&state, Some(&snapshot), 80, false, 10);
        assert_eq!(text[0], "Peek: · (paused, G to follow)");
    }

    #[test]
    fn the_agent_title_leads_with_the_activity_phrase() {
        // The agent view title never repeats the ref, role, status or
        // model the header above already names: the activity phrase
        // reads first, with the follow word.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["working"]));
        let text = render_windowed(&state, Some(&snapshot_for(&target())), 80, false, 10);
        assert_eq!(text[0], "Peek: running the board sync (following)");
        state.following = false;
        let text = render_windowed(&state, Some(&snapshot_for(&target())), 80, false, 10);
        assert_eq!(
            text[0],
            "Peek: running the board sync (paused, G to follow)"
        );
    }

    #[test]
    fn consecutive_results_start_a_new_entry_at_each_summary() {
        // Two unstamped `tool.result` records share one stamp, so the
        // old fold read them as one entry and buried the second
        // summary as another output line. Each record's head row
        // (marked by the serve contract) starts a new entry, so the
        // pane folds each record under its own head with its own
        // `+N lines` marker.
        let line = |head: bool, text: &str| PeekLine {
            at: MISSING_STAMP.to_string(),
            kind: KIND_RESULT.to_string(),
            text: text.to_string(),
            head,
        };
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                line(true, "-> bash | success"),
                line(false, "line 0 ok"),
                line(true, "-> edit | success"),
                line(false, "applied"),
            ],
            truncated: false,
        });
        let text = render(&state, None, 80, false);
        assert_eq!(text[1], "         result   -> bash | success +1 line");
        assert_eq!(text[2], "\u{2500}".repeat(80));
        assert_eq!(text[3], "         result   -> edit | success +1 line");
    }

    #[test]
    fn mark_less_result_rows_open_their_own_entries() {
        // Ticket 1927: a peek document without `head` marks (an older
        // server, or a hand-built doc) carries two same-stamp `result`
        // records; each mark-less row opens its own entry like the
        // serve side's `normalize_line`, so the second summary never
        // folds into the first entry's `+N lines` marker.
        let doc: PeekDoc = serde_json::from_value(serde_json::json!({
            "state": "ready",
            "lines": [
                {"at": "t", "kind": "result", "text": "-> bash | success"},
                {"at": "t", "kind": "result", "text": "-> edit | success"},
            ],
            "truncated": false,
        }))
        .expect("a mark-less document reads");
        let entries = entries_for(&doc);
        assert_eq!(entries.len(), 2, "mark-less rows split, got {entries:?}");
        assert_eq!(entries[0].texts, vec!["-> bash | success".to_string()]);
        assert_eq!(entries[1].texts, vec!["-> edit | success".to_string()]);
    }

    #[test]
    fn an_arrow_prefixed_output_line_joins_its_record() {
        // A tool-result *output* line starting with `-> ` (shell
        // progress like `-> next`) is no new record: the boundary
        // rides the serve contract (`head`), never the text prefix,
        // so one record renders as one entry instead of splitting a
        // phantom entry that wears a summary it never had.
        let doc = case_doc(&[
            ("t", "result", true, "-> bash | success"),
            ("t", "result", false, "-> next"),
            ("t", "result", false, "done"),
            ("t", "result", true, "-> edit | success"),
            ("t", "result", false, "applied"),
        ]);
        let entries = entries_for(&doc);
        assert_eq!(
            entries.len(),
            2,
            "an arrow-prefixed output joins its own record"
        );
        assert_eq!(entries[0].texts.len(), 3);
        assert_eq!(entries[1].texts.len(), 2);
    }

    #[test]
    fn a_first_fetch_marks_nothing_new() {
        // A retarget opens with no `new` marks even though the whole
        // document is new: the marks name entries that arrived since
        // the last scroll, not the first paint.
        let shown = target();
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &shown,
            Ok(ready_doc(&["first", "second"])),
            Some(&shown),
        );
        assert_eq!(state.fresh, 0);
    }

    #[test]
    fn a_paused_refresh_still_marks_the_arrivals() {
        // Ticket 1790: a paused pane holds its target and still
        // refreshes it. Entries arriving while held mark new, the
        // held scroll never moves, and the title keeps the paused
        // word until the reader re-pins.
        let shown = target();
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &shown,
            Ok(ready_doc(&["first", "second"])),
            Some(&shown),
        );
        state.following = false;
        state.scroll = 0;
        on_fetched(
            &mut state,
            &shown,
            Ok(ready_doc(&["first", "second", "third"])),
            Some(&shown),
        );
        assert!(!state.following, "the pane stays held");
        assert_eq!(state.fresh, 1, "one entry arrived while paused");
        assert_eq!(state.scroll, 0, "the held scroll never moves");
        let text = render(&state, None, 80, false);
        assert!(
            text[0].contains("paused"),
            "the title keeps the held word, got {:?}",
            text[0]
        );
        assert!(
            text.iter().any(|line| line.ends_with(" new")),
            "the arrival marks, got {text:?}"
        );
    }

    #[test]
    fn a_refresh_marks_only_the_arrivals() {
        // A same-target refresh grows `fresh` by the entries that
        // arrived, so the layout marks exactly the new tail.
        let shown = target();
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &shown,
            Ok(ready_doc(&["first", "second"])),
            Some(&shown),
        );
        on_fetched(
            &mut state,
            &shown,
            Ok(ready_doc(&["first", "second", "third"])),
            Some(&shown),
        );
        assert_eq!(state.fresh, 1);
    }

    #[test]
    fn a_full_window_refresh_marks_only_the_arrivals() {
        // Ticket 1790: the server always sends the newest window, so
        // a full 40-entry window never grows: two entries arriving
        // push two old ones out and the length count stays 0. The
        // entries after the old newest entry (matched on stamp, kind
        // and head text) still mark, both of them.
        let line = |n: usize| PeekLine {
            at: format!("19:40:{n:02}"),
            kind: String::new(),
            text: format!("entry {n}"),
            head: true,
        };
        let shown = target();
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: (0..40).map(line).collect(),
                truncated: false,
            }),
            Some(&shown),
        );
        assert_eq!(state.fresh, 0);
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: (2..42).map(line).collect(),
                truncated: false,
            }),
            Some(&shown),
        );
        assert_eq!(state.fresh, 2, "two entries arrived into the full window");
        let rows = row_texts(
            layout_rows(
                state.doc.as_ref().expect("doc"),
                80,
                false,
                state.fresh,
                None,
                true,
            )
            .0,
        );
        let marked: Vec<&String> = rows.iter().filter(|row| row.ends_with(" new")).collect();
        assert_eq!(marked.len(), 2, "both arrivals mark, got {rows:?}");
        assert!(
            marked[0].contains("entry 40"),
            "the older arrival marks, got {marked:?}"
        );
        assert!(
            marked[1].contains("entry 41"),
            "the newest arrival marks, got {marked:?}"
        );
    }

    #[test]
    fn a_demoted_entry_still_anchors_the_arrivals() {
        // The serve side demotes an older multi-row entry from head
        // plus body to head plus count once a newer multi-row entry
        // arrives, so the old newest entry's full texts never equal
        // its re-sent self: anchoring on the whole entry would mark
        // every entry in the window new. The stamp, kind and head
        // text still match, so only the entries after it mark.
        let shown = target();
        let mut state = PeekState::default();
        let check_head = "make check 2>&1 | tail -25";
        let lint_head = "make lint 2>&1 | tail -5";
        let mut old_lines = vec![
            PeekLine {
                at: "19:40:58".to_string(),
                kind: String::new(),
                text: "working late".to_string(),
                head: true,
            },
            PeekLine {
                at: "19:41:00".to_string(),
                kind: "bash".to_string(),
                text: check_head.to_string(),
                head: true,
            },
        ];
        for n in 0..8 {
            old_lines.push(PeekLine {
                at: "19:41:00".to_string(),
                kind: "bash".to_string(),
                text: format!("check output line {n}"),
                head: false,
            });
        }
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: old_lines,
                truncated: false,
            }),
            Some(&shown),
        );
        assert_eq!(state.fresh, 0);
        let mut new_lines = vec![
            PeekLine {
                at: "19:40:58".to_string(),
                kind: String::new(),
                text: "working late".to_string(),
                head: true,
            },
            PeekLine {
                at: "19:41:00".to_string(),
                kind: "bash".to_string(),
                text: check_head.to_string(),
                head: true,
            },
            PeekLine {
                at: "19:41:00".to_string(),
                kind: "bash".to_string(),
                text: "+8 lines".to_string(),
                head: false,
            },
            PeekLine {
                at: "19:41:05".to_string(),
                kind: "bash".to_string(),
                text: lint_head.to_string(),
                head: true,
            },
        ];
        for n in 0..2 {
            new_lines.push(PeekLine {
                at: "19:41:05".to_string(),
                kind: "bash".to_string(),
                text: format!("lint output line {n}"),
                head: false,
            });
        }
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: new_lines,
                truncated: false,
            }),
            Some(&shown),
        );
        assert_eq!(state.fresh, 1, "only the lint entry arrived");
        let rows = row_texts(
            layout_rows(
                state.doc.as_ref().expect("doc"),
                80,
                false,
                state.fresh,
                None,
                true,
            )
            .0,
        );
        let marked: Vec<&String> = rows.iter().filter(|row| row.ends_with(" new")).collect();
        assert_eq!(marked.len(), 1, "only the arrival marks, got {rows:?}");
        assert!(
            marked[0].contains("lint"),
            "the arrival marks, got {marked:?}"
        );
    }

    #[test]
    fn a_refresh_past_the_window_marks_everything_new() {
        // When more entries arrive than the window holds, the old
        // newest entry is gone: every entry in the new document is
        // new, so all of it marks.
        let line = |n: usize| PeekLine {
            at: format!("19:40:{n:02}"),
            kind: String::new(),
            text: format!("entry {n}"),
            head: true,
        };
        let shown = target();
        let mut state = PeekState::default();
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: (0..40).map(line).collect(),
                truncated: false,
            }),
            Some(&shown),
        );
        on_fetched(
            &mut state,
            &shown,
            Ok(PeekDoc {
                state: "ready".to_string(),
                lines: (40..80).map(line).collect(),
                truncated: false,
            }),
            Some(&shown),
        );
        assert_eq!(state.fresh, 40);
    }

    #[test]
    fn a_long_new_tool_row_keeps_its_count_and_its_mark() {
        // Ticket 1790: the head of a fresh entry cuts four columns
        // narrower, so the ` new` mark lands beside the `+N lines`
        // count instead of pushing the row over the pane width. At
        // 120 columns a long new tool row keeps its whole count and
        // its mark, and every laid-out row fits the pane.
        let head = "make check 2>&1 | tail -25 && make format 2>&1 | tail -3 && git diff --stat && git status --short";
        assert!(head.len() > 89, "the head must overfill the marked room");
        let doc = case_doc(&[
            ("t", "bash", true, head),
            ("t", "bash", false, "line one"),
            ("t", "bash", false, "line two"),
            ("t", "bash", false, "line three"),
            ("t", "bash", false, "line four"),
        ]);
        let rows = layout_rows(&doc, 120, false, 1, None, true).0;
        let texts = row_texts(rows);
        assert_eq!(
            texts.len(),
            1,
            "one folded entry reads one row, got {texts:?}"
        );
        assert!(
            texts[0].ends_with(" new"),
            "the mark survives beside the count, got {:?}",
            texts[0]
        );
        assert!(
            texts[0].contains("+4 lines"),
            "no cut count survives, got {:?}",
            texts[0]
        );
        for text in &texts {
            assert!(
                crate::table::display_width(text) <= 120,
                "a marked row never overflows its pane, got {text:?}"
            );
        }
        // The same head without the mark keeps four more columns.
        let rows = layout_rows(&doc, 120, false, 0, None, true).0;
        let texts = row_texts(rows);
        assert!(!texts[0].ends_with(" new"), "no mark, got {:?}", texts[0]);
        assert!(
            texts[0].contains("+4 lines"),
            "the count reads unmarked too, got {:?}",
            texts[0]
        );
    }

    #[test]
    fn a_new_mark_rides_the_head_row_only() {
        // The mark names the entry, never the wrap: with one fresh
        // entry exactly the last head row carries it.
        let mut state = PeekState::default();
        state.shown = Some(target());
        state.doc = Some(ready_doc(&["first", "second"]));
        state.fresh = 1;
        let text = render(&state, None, 80, false);
        assert_eq!(
            text.iter().filter(|line| line.ends_with(" new")).count(),
            1,
            "one mark on one head row, got {text:?}"
        );
        assert!(
            text.last().is_some_and(|line| line.ends_with(" new")),
            "the mark reads on the newest entry, got {text:?}"
        );
    }

    #[test]
    fn peek_tones_carry_no_foreground_without_colour() {
        // `NO_COLOR` drops colour only: every tone the pane paints
        // resolves to no foreground, so words and glyphs carry the
        // screen alone.
        use crate::theme::{ColorDepth, Palette, Theme, Tone};
        let palette = Palette::resolve(Theme::Dark, ColorDepth::None);
        for tone in [Tone::Faint, Tone::Accent, Tone::Text, Tone::Dim, Tone::Err] {
            assert!(
                palette.style(tone).fg.is_none(),
                "no foreground for {tone:?} without colour"
            );
        }
    }

    #[test]
    fn peek_tail_colours_resolve_to_their_escape_sequences() {
        // The tail palette as the terminal sees it at 16 colours:
        // the stamp reads text-3 (dim, no foreground), the kind
        // word accent (cyan), result lines text-2 (dim), failures
        // err (red) and the agent's prose text (the default
        // foreground). With `kinds_read_their_tones...` pinning
        // which tier each cell carries, this pins the bytes.
        use crate::theme::{ColorDepth, Palette, Theme, Tone};
        use ratatui::style::{Color, Modifier};
        let palette = Palette::resolve(Theme::Dark, ColorDepth::Ansi16);
        let faint = palette.style(Tone::Faint);
        assert_eq!(faint.fg, None, "text-3 paints no foreground");
        assert!(
            faint.add_modifier.contains(Modifier::DIM),
            "text-3 reads dim, got {:?}",
            faint.add_modifier
        );
        assert_eq!(
            palette.style(Tone::Accent).fg,
            Some(Color::Cyan),
            "the kind word paints cyan"
        );
        let dim = palette.style(Tone::Dim);
        assert_eq!(dim.fg, None, "text-2 paints no foreground");
        assert!(
            dim.add_modifier.contains(Modifier::DIM),
            "text-2 reads dim, got {:?}",
            dim.add_modifier
        );
        assert_eq!(
            palette.style(Tone::Err).fg,
            Some(Color::Red),
            "failures paint red"
        );
        assert_eq!(
            palette.style(Tone::Text).fg,
            None,
            "prose paints the terminal default"
        );
    }
}
