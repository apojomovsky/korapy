//! The app core: `update(&mut App, Event) -> Vec<Effect>` is pure.
//!
//! No IO and no clock read here: time arrives inside events. The
//! event loop (input thread, fetch worker, 1 Hz ticker feeding one
//! channel) lives in `main`; this module only owns the state and
//! the pure transition. Selection is by agent id, never by row
//! index, and a worker and a reviewer on one ticket stay two rows.

use crate::agents_view::{self, AgentsState};
use crate::client::{ClientError, SnapshotFetch};
use crate::clipboard::CopyOutcome;
use crate::constants::{retry_interval_s, BUILT_API_VERSION, BUILT_SCHEMA_VERSION};
use crate::home::HomeState;
use crate::keys::{is_sequence_prefix, lookup, Action, Mode};
use crate::layout::Pane;
use crate::limits::LimitsState;
use crate::model::{PeekDoc, Snapshot, TimelineDoc, VersionDoc};
use crate::peek::{PeekState, PeekTarget};
use crate::search::{self, Command};
use crate::theme::{self, Theme};
use crate::words;
use crate::{home, peek, popup};

/// What the screen shows on top of the snapshot.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Screen {
    /// The Home view.
    #[default]
    Home,
    /// The Agents screen: the ruled table of every agent.
    Agents,
    /// The full-screen agent view for one agent id.
    Agent,
}

/// The copy-status flash: the prompt-row line plus the ticks it
/// has left. A keypress clears it at once; the 1 Hz ticker clears
/// it after ten ticks, so the outcome stays visible for ten
/// seconds where the terminal ignores the OSC 52 sequence.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct YankFlash {
    /// The prompt-row line, naming how the copy went and, when one
    /// was copied, carrying the URL itself.
    pub line: String,
    /// Ticks left before the ticker clears the flash.
    pub ticks_left: u8,
}

/// Ticks a yank flash survives: the ten-second fallback the ticket
/// promises for terminals that refuse the OSC 52 sequence.
pub const YANK_TICKS: u8 = 10;

/// Footer state: ok (with the as-of age and the slow-read time
/// when a response took over 2 s), down or slow (with the last-good
/// as-of time, or the tried address before the first read), or a
/// schema warning.
#[derive(Debug, Clone, PartialEq)]
pub enum Footer {
    /// No snapshot yet; names the address it is trying.
    Waiting {
        /// The address being tried.
        addr: String,
    },
    /// Live data with its age in seconds.
    Ok {
        /// Seconds since the snapshot's own `now`.
        age_s: u64,
        /// The last read time in seconds, set only past 2 s.
        read_s: Option<u64>,
    },
    /// Down, retrying with backoff; keeps the last-good as-of time,
    /// or the tried address before the first read.
    Down {
        /// Seconds since the last good snapshot's `now`.
        age_s: u64,
        /// The address being tried; set before the first read.
        addr: Option<String>,
    },
    /// The local fleet read failed, retrying with backoff: the
    /// title and footer name what failed with the last-good age (or
    /// the live retry countdown before the first read), never old
    /// numbers as current. Only the direct read folds this; a dead
    /// API never touches the fleet footer anymore.
    DirectError {
        /// The direct reader's failure detail.
        detail: String,
        /// Seconds since the last good snapshot's `now`.
        age_s: u64,
    },
    /// Bad answer, retrying with backoff; keeps the last-good
    /// as-of time, or the tried address before the first read. The
    /// server answered but its answer is unreadable (an undecodable
    /// body, or one past the read cap), so the footer names the
    /// answered-but-unreadable sentence with the short reason,
    /// never unreachable.
    BadSnapshot {
        /// Seconds since the last good snapshot's `now`.
        age_s: u64,
        /// The address being tried; set before the first read.
        addr: Option<String>,
        /// The short failure reason (the decode error or the cap
        /// the body exceeded): every bad-answer sentence renders
        /// it, so the cause is never swallowed.
        detail: String,
    },
    /// Slow, retrying with backoff: the server answered TCP but its
    /// reply never arrived, so the footer names the elapsed read
    /// beside the last-good age (or the tried address before the
    /// first read), never the cannot-reach sentence.
    Slow {
        /// Seconds since the last good snapshot's `now`.
        age_s: u64,
        /// The address being tried; set before the first read.
        addr: Option<String>,
        /// Seconds the timed-out read already spent.
        elapsed_s: u64,
    },
    /// The schema moved under this binary, with the as-of age the
    /// ticker keeps fresh.
    SchemaWarning {
        /// The warning line.
        line: String,
        /// Seconds since the snapshot's own `now`.
        age_s: u64,
    },
    /// The server answered 401.
    WrongToken,
    /// The API major moved under this binary: fleet data refused.
    ApiMismatch {
        /// The refusal line.
        line: String,
    },
}

/// The pending key sequence: a count (`5j`) and a multi-key prefix
/// (`g` waiting for the second key of `gg`).
#[derive(Debug, Default)]
pub struct KeyState {
    /// The pending count, when digits arrived before the motion.
    pub count: Option<u32>,
    /// The pending first key of a two-key sequence.
    pub prefix: Option<char>,
}

/// The whole app state.
#[derive(Debug, Default)]
pub struct App {
    /// The current screen.
    pub screen: Screen,
    /// The last good snapshot, when one arrived: always a direct
    /// read of the local host, never a saved copy, so old numbers
    /// can never present as current.
    pub snapshot: Option<Snapshot>,
    /// The ETag of the last good snapshot, for 304s.
    pub etag: Option<String>,
    /// The last `schema_version` seen on either route: the startup
    /// version answer and every fresh snapshot mirror it here, so a
    /// snapshot carrying a different schema emits a version re-check
    /// (design 2.4 step 1).
    pub last_schema: Option<u32>,
    /// The selected agent id (never a row index).
    pub selected: Option<String>,
    /// The `--addr` base the TUI polls (`HOST:PORT`): the TUI
    /// prefixes it onto the snapshot's hash routes, so the shown and
    /// yanked dashboard URLs open where this TUI reads. Set once at
    /// startup from the client address; the draw paths never parse
    /// flags or the environment themselves.
    pub server_addr: String,
    /// The modal Enter popup (ticket 1553): `None` on Home with no
    /// popup, `Some` while the popup holds focus over a dimmed Home.
    pub popup: Option<popup::Popup>,
    /// The toast box bottom-right (ticket 1553): copy, refetch and
    /// peek outcomes. A new toast replaces the old; the ticker ages
    /// it out (2 s success, 4 s error).
    pub toast: Option<popup::Toast>,
    /// The next answer sequence id: every `RunAnswer`/`RunNudge`
    /// carries a fresh one, so a stale `AnswerDone` never nudges and
    /// never touches rows it no longer owns.
    pub answer_seq: u64,
    /// The in-flight answer send, while one answers.
    pub answer_inflight: Option<AnswerInflight>,
    /// The kept-draft promise the toast waits on: which save the
    /// shown `failed, draft kept (...)` toast belongs to. The save
    /// outcome folds back as `DraftSaved`, which corrects the toast
    /// only while this promise still matches it, consuming the
    /// promise on correction, so one save's outcome never rewrites
    /// another send's toast.
    pub draft_promise: Option<DraftPromise>,
    /// The exact `korapy answer ...` command the last send showed
    /// when no `korapy` sat on PATH, so `y` yanks it while its
    /// toast still shows. The toast gates the yank: any newer
    /// toast (or none) falls back to the ticket URL. The yanked
    /// text keeps the send's `--root` scope; the shown toast never
    /// does, so no absolute path reaches the screen.
    pub answer_yank: Option<String>,
    /// The command text the missing-`korapy` toast shows (the send
    /// without `--root`): while this text still shows as the toast,
    /// `y` yanks `answer_yank` instead of the ticket URL.
    pub answer_shown: Option<String>,
    /// Whether the last fold saw the server down (for the
    /// outage-change toast: an outage stays in the title row and a
    /// toast fires only on a change).
    pub was_down: bool,
    /// The yanked-URL flash on the prompt row, if one reads.
    pub yank: Option<YankFlash>,
    /// Consecutive missed polls.
    pub missed: u32,
    /// The pending key sequence (count and multi-key prefix).
    pub keys: KeyState,
    /// The Home slot: T2 owns its rows and motions.
    pub home: HomeState,
    /// The Agents slot: the one sort the table shows.
    pub agents: AgentsState,
    /// Where the full-screen agent view returns: the screen its
    /// `Enter` opened it from (Home or Agents), so `Esc` and `q`
    /// back out to the table the operator came from.
    pub agent_return: Screen,
    /// The peek slot: T3 owns its text and follow pin.
    pub peek: PeekState,
    /// The T5 search box: the query, its editing flag and the index
    /// into the current matches the cursor sits on.
    pub search: search::SearchState,
    /// The T5 `:` command line: its buffer and its editing flag.
    pub command: search::CommandState,
    /// The one resolved palette every draw path shares: the theme
    /// and the depth, both read once at startup. A `:theme` switch
    /// re-resolves it from the stored depth and the stored `auto`
    /// answer below, so no draw path reads the environment itself.
    pub palette: theme::Palette,
    /// The stored `auto` answer, resolved once at startup from
    /// `COLORFGBG`: what `:theme auto` maps to without re-reading
    /// the environment on every switch.
    pub auto_theme: Theme,
    /// The ASCII glyph set: `--ascii`, its automatic fallback, or
    /// `:ascii` at runtime.
    pub ascii: bool,
    /// The startup automatic ASCII fallback (a non-UTF-8 locale or
    /// `TERM=linux`), resolved once and stored: the draw paths read
    /// this instead of the environment on every frame.
    pub auto_ascii: bool,
    /// The limits slot: a later ticket owns its pane.
    pub limits: LimitsState,
    /// The snapshot poll interval in seconds, the base of the
    /// shared retry backoff. Set once at startup from the parsed
    /// config alongside the address in the waiting footer.
    pub poll_s: u64,
    /// Seconds until the next snapshot retry while down: the live
    /// countdown the cold header names. Re-armed from the
    /// scheduler's current wait on every failed poll (and on `r`,
    /// which restamps the worker's timer), ticked down once per
    /// second, re-armed to the bare interval on the first success,
    /// so the header counts to the retry instead of naming the
    /// bare interval.
    pub retry_in_s: u64,
    /// The footer state.
    pub footer: Option<Footer>,
    /// Whether the program asked to quit.
    pub quit: bool,
    /// The ticker second of the last `Tick`: the Log tab paces its
    /// timeline refetch from here (at most every 10 s while open),
    /// so the pure core needs no clock of its own.
    pub tick_s: u64,
}

/// Events into the pure transition: time arrives inside them.
#[derive(Debug, Clone)]
pub enum Event {
    /// A keypress in a mode.
    Key {
        /// The key string as the key table names it.
        key: String,
    },
    /// The 1 Hz ticker: the wall-clock second it fired.
    Tick {
        /// The current epoch second; `update` derives the as-of age
        /// from the snapshot's own `now`, so the transition stays pure.
        now_epoch_s: u64,
    },
    /// A snapshot fetch answered: the worker hands the client result
    /// over untouched and `update` folds it through `note_fetch`, so
    /// the direct and worker polls share the one path.
    Fetched(Result<SnapshotFetch, ClientError>),
    /// The startup probe's answers in one event: the version check
    /// and the first snapshot poll (`None` while an API-major
    /// refusal holds, exactly like the skipped direct poll). Both
    /// fold in poll order under the single draw `step` owns, so the
    /// first paint after a blank screen lands whole instead of
    /// diffing the live frame against an intermediate frame.
    Started {
        /// The version answer, when the route answered.
        version: Option<VersionDoc>,
        /// The first snapshot answer, unless a refusal skipped it.
        fetch: Option<Result<SnapshotFetch, ClientError>>,
    },
    /// A version fetch answered: the worker's version-only poll
    /// while an API refusal holds, or a re-check after a schema
    /// change. `None` means the version route did not answer.
    Version {
        /// The version document, when the poll succeeded.
        version: Option<VersionDoc>,
    },
    /// The user asked to quit (`q` on Home, `Ctrl-C` anywhere).
    Quit,
    /// A peek fetch answered: the worker's follow poll or an explicit
    /// refresh hands the client result over untouched and `update`
    /// folds it, so both paths share the one fold.
    PeekFetched {
        /// The target the fetch went out for; a stale answer (no
        /// longer the resolved target) is dropped.
        target: PeekTarget,
        /// The client answer for that target.
        result: Result<PeekDoc, ClientError>,
    },
    /// A timeline fetch answered: the worker hands the client result
    /// over untouched and `update` folds it. `None` is the route's
    /// 404 (an unknown repo or a ticket no source knows): the Log
    /// tab keeps the snapshot ladder with the older-data note, like
    /// any other failed fetch, and invents nothing.
    TimelineFetched {
        /// The ticket repo the fetch went out for.
        repo: String,
        /// The ticket number the fetch went out for.
        number: u64,
        /// The client answer for that target.
        result: Result<Option<TimelineDoc>, ClientError>,
    },
    /// A copy finished: the main loop performed `Yank` through
    /// the clipboard routes and hands the outcome back, and the
    /// core flashes the status line from it. The loop carries the
    /// sequence id the copy was issued with and drops answers that
    /// do not match the latest `y`, so a slow copy can never
    /// overwrite a fresh flash.
    CopyDone {
        /// The copied (or refused) URL.
        url: String,
        /// How the copy went.
        outcome: CopyOutcome,
        /// The sequence id the loop issued this copy with.
        seq: u64,
    },
    /// An answer run finished: the main loop ran `RunAnswer`
    /// through the answer seam and hands the outcome back. A stale
    /// answer (no longer the in-flight send, or its popup gone)
    /// still toasts (the send happened) but never nudges and
    /// never touches the rows.
    AnswerDone {
        /// The sequence id the loop issued this send with.
        seq: u64,
        /// The run outcome: the exit code and capped streams, or
        /// the IO kind when nothing ran (no `korapy` on PATH).
        result: AnswerRunResult,
    },
    /// A nudge run finished: the main loop ran `RunNudge` and hands
    /// back whether the waiting agent was reached. The answer stands
    /// either way; a miss only changes the toast words.
    NudgeDone {
        /// The sequence id the loop issued this nudge with.
        seq: u64,
        /// Whether the nudge run exited 0.
        ok: bool,
    },
    /// A draft load finished: the main loop read the kept text for
    /// this decision ref and box kind (or found none) and hands it
    /// back. A load for a closed box, a moved decision, the other
    /// box kind, or text typed meanwhile changes nothing.
    DraftLoaded {
        /// The decision ref the load went out for.
        reference: String,
        /// Which box the loaded draft belongs to.
        kind: crate::drafts::DraftKind,
        /// The kept text, or `None` when no draft waits.
        text: Option<String>,
    },
    /// A draft save finished: the main loop wrote the kept text (or
    /// tried to) and hands the outcome back. A failed save corrects
    /// the kept-draft toast the failed post promised, so the screen
    /// never claims words kept that never landed.
    DraftSaved {
        /// The decision ref the save went out for.
        reference: String,
        /// Which box the saved draft belongs to.
        kind: crate::drafts::DraftKind,
        /// Whether the write landed.
        saved: bool,
    },
    /// Pasted text: the terminal wrapped a bracketed paste, so the
    /// whole paste lands as one event instead of keystrokes. The
    /// fold inserts it literally (newlines included) into whatever
    /// typed-text mode reads: the answer box, the `:` line or the
    /// `/` search. Anywhere else it changes nothing, so a paste can
    /// never send an answer or fire a key.
    Paste {
        /// The pasted text, exactly as the terminal delivered it.
        text: String,
    },
    /// The terminal size changed (or was read at startup): the
    /// Home half-screen motions derive from this, never from a
    /// hardcoded height.
    Resize {
        /// The terminal width in columns.
        width: u16,
        /// The terminal height in rows.
        height: u16,
    },
}

/// Effects out of the pure transition: IO the loop performs.
#[derive(Debug, Clone, PartialEq)]
pub enum Effect {
    /// Fetch the snapshot now.
    FetchSnapshot,
    /// Re-read `GET /v1/version`: a fresh snapshot carried a
    /// `schema_version` different from the last one seen.
    FetchVersion,
    /// Fetch peek for one ticket, role and agent id (the fetch sends
    /// only repo, number and role; the id keys the fold).
    FetchPeek {
        /// The agent id naming this peek.
        id: String,
        /// The ticket repo.
        repo: String,
        /// The ticket number.
        number: u64,
        /// The agent role.
        role: Option<String>,
    },
    /// Fetch the timeline for one popup ticket (repo and number):
    /// the Log tab maps its steps and events while it answers and
    /// falls back to the snapshot ladder with the older-data note
    /// when the fetch fails.
    FetchTimeline {
        /// The ticket repo.
        repo: String,
        /// The ticket number.
        number: u64,
    },
    /// Copy one URL through the clipboard routes (tmux inside
    /// tmux, else OSC 52). The main loop performs the copy and folds
    /// the outcome back as `CopyDone`; only that event sets the
    /// prompt-row flash, so the line always names what happened.
    Yank(String),
    /// Run `korapy answer` with one built argv (argv only, never a
    /// shell string; the TUI holds no token and calls no forge).
    /// The main loop runs it off the UI thread and folds the outcome
    /// back as `AnswerDone` with the same sequence id.
    RunAnswer {
        /// The sequence id the fold matches the answer against.
        seq: u64,
        /// The `korapy answer` argv, without the binary.
        argv: Vec<String>,
    },
    /// Run the `resume` nudge with one built argv after a posted
    /// answer names a waiting agent. Best effort: the answer stands
    /// when the nudge cannot be delivered.
    RunNudge {
        /// The sequence id the fold matches the nudge against.
        seq: u64,
        /// The `korapy resume` argv, without the binary.
        argv: Vec<String>,
    },
    /// Load the kept draft for one decision ref and box kind. The
    /// main loop reads the draft file and folds the text back as
    /// `DraftLoaded`.
    DraftLoad {
        /// The decision ref whose draft reads.
        reference: String,
        /// Which box the draft belongs to.
        kind: crate::drafts::DraftKind,
    },
    /// Save the open box text as the kept draft for one decision ref
    /// and box kind. The main loop writes it owner-only and folds the
    /// outcome back as `DraftSaved`; a failed write after a failed
    /// post corrects the kept-draft toast, and anywhere else the box
    /// keeps the text.
    DraftSave {
        /// The decision ref the draft belongs to.
        reference: String,
        /// Which box the draft belongs to.
        kind: crate::drafts::DraftKind,
        /// The kept text.
        text: String,
    },
    /// Delete the kept draft for one decision ref and box kind: the
    /// post landed, so the words live in the ticket now. A missing
    /// file deletes to success.
    DraftDelete {
        /// The decision ref whose draft goes.
        reference: String,
        /// Which box the draft belongs to.
        kind: crate::drafts::DraftKind,
    },
    /// Quit the program with this exit code.
    Quit(i32),
}

/// One answer run outcome, as the event carries it: the exit code
/// and capped streams, or the IO kind when nothing ran. `Clone` so
/// tests can replay runs without spawning anything.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AnswerRunResult {
    /// The run exited: the code plus the capped streams.
    Ran {
        /// The process exit code.
        code: i32,
        /// Capped stdout, for the failure toast when refused.
        stdout: String,
        /// Capped stderr, for the failure toast when refused.
        stderr: String,
    },
    /// Nothing ran: the IO kind (`NotFound` reads as no `korapy` on
    /// PATH and shows the exact command to yank instead).
    Failed(std::io::ErrorKind),
}

/// Which save a shown kept-draft toast waits on: the fold matches
/// `DraftSaved` against this, so a failed save corrects only the
/// toast its own failed post promised, never another send's.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DraftPromise {
    /// The decision ref the promised save went out for.
    pub reference: String,
    /// Which box the promised save belongs to.
    pub kind: crate::drafts::DraftKind,
    /// The exact kept-promise toast text the fold corrects.
    pub message: String,
    /// The failure cause the kept toast names: the fold renders
    /// the correction from this instead of re-deriving it by
    /// parsing the toast, so a later toast-format change (or an
    /// unbalanced cause) never leaves the kept claim on screen.
    pub cause: String,
}

/// One in-flight answer send: the fold matches `AnswerDone` against
/// this, so a stale answer never nudges and never touches rows it
/// no longer owns.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnswerInflight {
    /// The sequence id the send went out with.
    pub seq: u64,
    /// The decision ref the send answers.
    pub reference: String,
    /// The picked option number, when one was picked.
    pub option: Option<usize>,
    /// The typed text, when one was typed.
    pub message: Option<String>,
    /// Whether the send asks instead of answering.
    pub discuss: bool,
    /// Whether the popup named a live agent row: only then does a
    /// posted answer nudge the waiting agent.
    pub has_agent: bool,
    /// The ops root the send scoped to (the snapshot's root at send
    /// time, or `None` on an old server): the fold reuses it, so a
    /// refresh between send and fold never moves the yanked command
    /// or the nudge onto a root the send never used.
    pub ops_root: Option<String>,
}

/// Fold one finished answer send: toast the result, keep or drop
/// the draft, and nudge the waiting agent when one was named. A
/// stale answer (no longer the in-flight send) changes nothing.
fn fold_answer_done(app: &mut App, seq: u64, result: AnswerRunResult) -> Vec<Effect> {
    let Some(pending) = app.answer_inflight.clone() else {
        return Vec::new();
    };
    if pending.seq != seq {
        return Vec::new();
    }
    // Terminal arms below clear the in-flight send, except the
    // posted-with-nudge path, which keeps it until the nudge folds.
    let same_popup = app
        .popup
        .as_ref()
        .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
        .and_then(|item| item.ref_.clone())
        .is_some_and(|shown| shown == pending.reference);
    match result {
        AnswerRunResult::Failed(std::io::ErrorKind::NotFound) => {
            // No `korapy` on PATH: the exact command shows instead,
            // so the maintainer can yank and run it elsewhere. The
            // mode stays, and the draft stays with it.
            let argv = crate::answer_run::answer_argv(
                &pending.reference,
                pending.option,
                pending.message.as_deref(),
                pending.discuss,
            )
            .unwrap_or_else(|| vec!["answer".to_string(), pending.reference.clone()]);
            // The yank keeps the scope the send went out with, so
            // it pastes runnable elsewhere even when the snapshot
            // refreshed since; the shown toast drops `--root`, so no
            // absolute path reaches the screen.
            let scoped =
                crate::answer_run::with_specific_root(argv.clone(), pending.ops_root.as_deref());
            let command = crate::answer_run::display_command(&scoped);
            let shown = crate::answer_run::display_command(&argv);
            app.answer_inflight = None;
            app.answer_yank = Some(command);
            app.answer_shown = Some(shown.clone());
            toast_error(app, shown);
            Vec::new()
        }
        AnswerRunResult::Failed(kind) => {
            // The run never started: a deadline kill reads timed
            // out, anything else names its kind. A decision with no
            // configured project reads the cannot-answer words
            // instead of a bare reason (with the URL to yank), so the
            // refusal is never silent. Typed words still save as the
            // draft either way.
            let reason = if kind == std::io::ErrorKind::TimedOut {
                "timed out".to_string()
            } else {
                format!("{kind}")
            };
            app.answer_inflight = None;
            if decision_has_no_project(app, &pending.reference) {
                return cannot_answer_here(app, &pending, &reason);
            }
            toast_error(app, format!("answer failed: {reason}"));
            keep_failed_draft(app, &pending, &reason)
        }
        AnswerRunResult::Ran {
            code,
            stdout,
            stderr,
        } => {
            if code != 0 {
                // A refused send keeps its words: the box text saves
                // as the draft, and a risky refusal lands the confirm
                // screen, which prints why and never sends `--confirm`.
                // A decision with no configured project reads the
                // cannot-answer words instead of a bare code.
                if code == 4 && same_popup {
                    let labels = popup_decision_labels(app);
                    if popup::is_risky(&labels) {
                        if let Some(pop) = app.popup.as_mut() {
                            pop.answer_mode = popup::AnswerMode::ConfirmRisky {
                                labels: popup::risky_labels(&labels),
                                option: pending.option,
                                message: pending.message.clone(),
                                discuss: pending.discuss,
                            };
                        }
                    }
                }
                // The toast names the command's own first error
                // line with the exit code; the draft still saves.
                let reason = crate::answer_run::failure_reason(&stderr, &stdout);
                let cause = words::failure_cause(code, &reason);
                app.answer_inflight = None;
                if decision_has_no_project(app, &pending.reference) {
                    return cannot_answer_here(app, &pending, &cause);
                }
                toast_error(app, words::toast_answer_failed(code, &reason));
                return keep_failed_draft(app, &pending, &cause);
            }
            let message = match (pending.option, pending.discuss) {
                (Some(number), _) => words::toast_answered_option(&pending.reference, number),
                (None, true) => words::toast_asked(&pending.reference),
                (None, false) => words::toast_answered_text(&pending.reference),
            };
            app.toast = Some(popup::Toast {
                message,
                error: false,
                ticks_left: popup::TOAST_OK_TICKS,
            });
            if same_popup {
                if let Some(pop) = app.popup.as_mut() {
                    pop.answer_mode = popup::AnswerMode::Pick;
                    pop.answer_text.clear();
                    pop.draft_restored = false;
                }
            }
            let mut effects = vec![Effect::DraftDelete {
                reference: pending.reference.clone(),
                kind: draft_kind_for_send(pending.discuss),
            }];
            // Right after the comment posts, the waiting agent gets
            // nudged (resuming its session with a one-line note), so
            // it continues without waiting for the next loop pass.
            // Only a named live agent row nudges: without one there
            // is nobody to resume, and the toast above already says
            // what landed. The note says asked after a question, so
            // the resumed agent reads the right verb.
            if pending.has_agent {
                let note = if pending.discuss {
                    crate::answer_run::nudge_note_question(&pending.reference)
                } else {
                    crate::answer_run::nudge_note(&pending.reference)
                };
                if let Some(argv) = crate::answer_run::nudge_argv(&pending.reference, &note) {
                    // The nudge shares the answer's scope: the same
                    // server root the send went out with, even when
                    // the snapshot refreshed since.
                    let argv =
                        crate::answer_run::with_specific_root(argv, pending.ops_root.as_deref());
                    effects.push(Effect::RunNudge { seq, argv });
                    // The in-flight send stays until the nudge folds:
                    // a stale nudge changes nothing, and the answer
                    // toast above already says what landed.
                    return effects;
                }
            }
            app.answer_inflight = None;
            effects
        }
    }
}

/// Whether a decision ref names a ticket with no configured
/// project: the snapshot item exists but carries no project, so
/// nothing on this host watches the answer and a refused post must
/// say so in words instead of a bare code.
fn decision_has_no_project(app: &App, reference: &str) -> bool {
    decision_project(app, reference)
        .is_some_and(|project| project.as_deref().is_none_or(|name| name.is_empty()))
}

/// The snapshot project for a decision ref, or `None` when no
/// decision item carries that ref.
fn decision_project(app: &App, reference: &str) -> Option<Option<String>> {
    let doc = app.snapshot.as_ref()?;
    crate::home::needs_items(doc)
        .into_iter()
        .find(|item| item.ref_.as_deref() == Some(reference))
        .map(|item| item.project.clone())
}

/// The cannot-answer refusal for a failed post on a decision with
/// no configured project: the required sentence carrying the cause
/// (the exit code and the command's first error line), the draft
/// kept, and the ticket URL on `y`, so the maintainer can open the
/// ticket. Never a silent failure or a missing row. The sentence
/// wins the toast: a kept draft restores itself on the next open
/// with `draft restored`.
fn cannot_answer_here(app: &mut App, pending: &AnswerInflight, cause: &str) -> Vec<Effect> {
    let effects = keep_failed_draft(app, pending, cause);
    app.toast = Some(popup::Toast {
        message: words::cannot_answer_here_cause(cause),
        error: true,
        ticks_left: popup::TOAST_ERR_TICKS,
    });
    // The refusal toast carries no kept promise, so no save outcome
    // may rewrite it: the promise dies with the toast it belonged to.
    app.draft_promise = None;
    app.answer_yank = failure_ticket_url(app, pending);
    effects
}

/// The ticket URL `y` yanks after a refused post: the server-sent
/// ticket URL when one parses, else the dashboard route for the
/// pending ref under the polled address. `None` when neither
/// resolves, and `y` falls back to the ticket URL path as before.
fn failure_ticket_url(app: &App, pending: &AnswerInflight) -> Option<String> {
    if let Some(url) = popup_yank_url(app) {
        return Some(url);
    }
    let (repo, number) = words::ticket_parts(&pending.reference)?;
    Some(words::dashboard_url(
        &app.server_addr,
        &format!("#/t/{repo}/{number}"),
    ))
}

/// The draft kind for a send: a discuss send keeps the question
/// draft, every other send the answer draft.
fn draft_kind_for_send(discuss: bool) -> crate::drafts::DraftKind {
    if discuss {
        crate::drafts::DraftKind::Discuss
    } else {
        crate::drafts::DraftKind::Answer
    }
}

/// Keep a failed send's words: the typed text saves as the draft
/// and the toast names the cause in words (`failed, draft kept
/// (exit 4)`), so the next open of the same box restores them. The
/// promise is optimistic: the save outcome folds back as
/// `DraftSaved`, which corrects the toast when the write never
/// lands. An option-only failure keeps the exit-code toast the fold
/// already set: there are no words to keep.
fn keep_failed_draft(app: &mut App, pending: &AnswerInflight, cause: &str) -> Vec<Effect> {
    let text = pending.message.clone().or_else(|| {
        app.popup
            .as_ref()
            .map(|pop| pop.answer_text.clone())
            .filter(|text| !text.trim().is_empty())
    });
    let Some(text) = text.filter(|text| !text.trim().is_empty()) else {
        return Vec::new();
    };
    let kind = draft_kind_for_send(pending.discuss);
    let message = words::draft_kept_cause(cause);
    app.toast = Some(popup::Toast {
        message: message.clone(),
        error: true,
        ticks_left: popup::TOAST_ERR_TICKS,
    });
    // The toast promises this save: its outcome folds back as
    // `DraftSaved`, which corrects the toast only while the promise
    // still matches.
    app.draft_promise = Some(DraftPromise {
        reference: pending.reference.clone(),
        kind,
        message,
        cause: cause.to_string(),
    });
    vec![Effect::DraftSave {
        reference: pending.reference.clone(),
        kind,
        text,
    }]
}

/// The pure transition: no IO, no clock read. After every event the
/// peek text is reconciled with the resolved target, so a selection
/// or snapshot that addresses nothing clears the old text instead of
/// leaving it under the wrong title.
pub fn update(app: &mut App, event: Event) -> Vec<Effect> {
    let effects = update_event(app, event);
    peek::sync_shown(
        app.snapshot.as_ref(),
        app.selected.as_deref(),
        &mut app.peek,
    );
    effects
}

/// The event arms of the pure transition, before the peek sync.
fn update_event(app: &mut App, event: Event) -> Vec<Effect> {
    match event {
        Event::Key { key } => update_key(app, &key),
        Event::Paste { text } => paste_text(app, text),
        Event::Tick { now_epoch_s } => {
            // Only the as-of footers tick: ok, down and the schema
            // warning derive their age from the snapshot's own `now`,
            // so the down age keeps counting across the 1 Hz beats
            // between polls while a warning or a refusal stays on
            // screen until a better answer arrives.
            let age_s = app.as_of_age(now_epoch_s);
            match &mut app.footer {
                Some(Footer::Ok { age_s: slot, .. })
                | Some(Footer::Down { age_s: slot, .. })
                | Some(Footer::Slow { age_s: slot, .. })
                | Some(Footer::DirectError { age_s: slot, .. })
                | Some(Footer::BadSnapshot { age_s: slot, .. })
                | Some(Footer::SchemaWarning { age_s: slot, .. }) => *slot = age_s,
                _ => {}
            }
            // The retry countdown ticks down with the same beat the
            // worker's timer runs on, so the header shows the
            // seconds left, not the bare interval.
            if matches!(
                app.footer,
                Some(Footer::Down { .. })
                    | Some(Footer::Slow { .. })
                    | Some(Footer::DirectError { .. })
                    | Some(Footer::BadSnapshot { .. })
            ) {
                app.retry_in_s = app.retry_in_s.saturating_sub(1);
            }
            // The copy-status flash ages out after ten ticks: a
            // keypress clears it sooner.
            if let Some(flash) = app.yank.as_mut() {
                flash.ticks_left = flash.ticks_left.saturating_sub(1);
                if flash.ticks_left == 0 {
                    app.yank = None;
                }
            }
            // Toasts age out on the same beat: success 2 s, error 4 s.
            // A new toast replaces the old (no queue), so only one
            // ever ticks here.
            if let Some(toast) = app.toast.as_mut() {
                toast.ticks_left = toast.ticks_left.saturating_sub(1);
                if toast.ticks_left == 0 {
                    app.toast = None;
                }
            }
            // The Log tab refetches while its popup stays open: a
            // newer snapshot generation refetches at once, otherwise
            // at most every 10 s. The fetch runs on the worker, so
            // the beat never blocks on a silent server.
            app.tick_s = now_epoch_s;
            if app.popup.is_some() && log_fetch_due(app, now_epoch_s) {
                return timeline_fetch_for_popup(app);
            }
            Vec::new()
        }
        // The worker and the direct poll share `note_fetch`: one path
        // folds every fetch answer, so a worker 401 keeps its
        // WrongToken exactly like a direct one.
        Event::Fetched(answer) => app.note_fetch(answer),
        // The startup probe's answers fold in poll order, version
        // first like the direct startup path, under the one draw the
        // caller owns: no intermediate frame ever reaches the screen.
        Event::Started { version, fetch } => {
            let mut effects = update_event(app, Event::Version { version });
            if let Some(fetch) = fetch {
                effects.extend(update_event(app, Event::Fetched(fetch)));
            }
            effects
        }
        Event::Version { version } => {
            let was_refused = matches!(app.footer, Some(Footer::ApiMismatch { .. }));
            if let Some(doc) = version {
                let check = check_version(&doc);
                app.note_version(&doc);
                // A mid-run major change refuses the API-fed panes
                // only, never the directly-read fleet: the footer
                // carries the refusal while Home and Agents keep
                // drawing from the host.
                if was_refused && !matches!(check, VersionCheck::ApiMismatch { .. }) {
                    // The server was rebuilt back to a compatible
                    // major: drop the refusal and resume snapshot
                    // polling at once. A schema warning the
                    // re-check just set survives; only a clean
                    // match restores the live footer.
                    if matches!(check, VersionCheck::Current) {
                        let age_s = app.footer_age().unwrap_or(0);
                        app.footer = if app.snapshot.is_some() {
                            Some(Footer::Ok {
                                age_s,
                                read_s: None,
                            })
                        } else {
                            None
                        };
                    }
                    return vec![Effect::FetchSnapshot];
                }
            }
            // A failed version poll while refused keeps the refusal
            // and the version-only cadence. A failed re-check after
            // a schema change keeps the snapshot the poll just
            // stored but must not absorb the move: `note_fetch`
            // already advanced `last_schema` to the new schema, so
            // without a reset every later poll at that schema stays
            // quiet and the newer-schema data renders under a
            // permanent ok. Reset toward the built-for schema so the
            // next fresh poll re-emits the re-check.
            if !was_refused {
                if let Some(snapshot) = &app.snapshot {
                    let fresh = snapshot.schema_version;
                    if fresh != BUILT_SCHEMA_VERSION
                        && app.last_schema == Some(fresh)
                        && !matches!(app.footer, Some(Footer::SchemaWarning { .. }))
                    {
                        app.last_schema = Some(BUILT_SCHEMA_VERSION);
                    }
                }
            }
            Vec::new()
        }
        Event::Quit => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        Event::CopyDone { url, outcome, .. } => {
            // The loop performed the copy; the toast names the
            // outcome, so a copy never reads as silent. Stale
            // answers never reach this fold: the loop drops any
            // `CopyDone` whose sequence id is not the latest `y`
            // before stepping. The toast carries the acceptance
            // shape (`copied ticket URL, 42 chars`, `copy sent,
            // terminal did not answer`, `copy failed: <reason>`);
            // the prompt row stays clear, so the outcome never
            // reads twice.
            let (message, error) = match &outcome {
                CopyOutcome::ViaTmux => (words::toast_copied_line(&url), false),
                CopyOutcome::ViaTmuxClipboardOff
                | CopyOutcome::SentToTerminal
                | CopyOutcome::TmuxFailedSentToTerminal(_) => (words::toast_sent_line(), false),
                CopyOutcome::Failed(reason) => (
                    words::toast_failed_line(words::toast_fail_reason(reason)),
                    true,
                ),
            };
            app.toast = Some(popup::Toast {
                message,
                error,
                ticks_left: if error {
                    popup::TOAST_ERR_TICKS
                } else {
                    popup::TOAST_OK_TICKS
                },
            });
            Vec::new()
        }
        Event::AnswerDone { seq, result } => fold_answer_done(app, seq, result),
        Event::NudgeDone { seq, ok } => {
            // The answer stands either way; only the toast words
            // change, and the in-flight send clears. A stale nudge
            // (no longer the in-flight send) changes nothing.
            if app
                .answer_inflight
                .as_ref()
                .is_some_and(|pending| pending.seq == seq)
            {
                app.answer_inflight = None;
                app.toast = Some(popup::Toast {
                    message: if ok {
                        words::POSTED_NUDGED.to_string()
                    } else {
                        words::POSTED_NEXT_PASS.to_string()
                    },
                    error: false,
                    ticks_left: popup::TOAST_OK_TICKS,
                });
            }
            Vec::new()
        }
        Event::DraftLoaded {
            reference,
            kind,
            text,
        } => {
            // A load for a closed box, a moved decision, the other
            // box kind, or text typed meanwhile changes nothing: the
            // draft never clobbers newer words, and a kept question
            // never restores as an answer.
            let same_ref = app
                .popup
                .as_ref()
                .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
                .and_then(|item| item.ref_.clone())
                .is_some_and(|shown| shown == reference);
            if !same_ref {
                return Vec::new();
            }
            let same_box = matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Edit { target })
                    if draft_kind_for_target(target) == Some(kind)
            );
            if !same_box {
                return Vec::new();
            }
            if !app
                .popup
                .as_ref()
                .map(|pop| pop.answer_text.is_empty())
                .unwrap_or(false)
            {
                return Vec::new();
            }
            if let Some(kept) = text {
                if kept.trim().is_empty() {
                    return Vec::new();
                }
                if let Some(pop) = app.popup.as_mut() {
                    pop.answer_text = kept;
                    pop.draft_restored = true;
                }
            }
            Vec::new()
        }
        Event::DraftSaved {
            reference,
            kind,
            saved,
        } => {
            // A save that never landed corrects the kept promise the
            // failed post toasted, so the screen never claims words
            // kept that never landed. The correction lands only
            // while the promise still matches the event and the toast
            // still shows the promised text: another box's save, a
            // later toast, or an already corrected one never rewinds,
            // and a landed save never consumes the promise out from
            // under a newer failure's words. Only a correction
            // consumes the promise.
            if !saved {
                if let Some(promise) = app.draft_promise.clone() {
                    if promise.reference == reference && promise.kind == kind {
                        if let Some(toast) = app.toast.as_mut() {
                            if toast.message == promise.message {
                                // The correction parses the shown
                                // toast and falls back to the carried
                                // cause, so an unparseable kept toast
                                // still corrects instead of claiming
                                // words kept that never landed.
                                toast.message = words::correct_unsaved_draft(&toast.message)
                                    .unwrap_or_else(|| words::draft_not_kept_cause(&promise.cause));
                                app.draft_promise = None;
                            }
                        }
                    }
                }
            }
            Vec::new()
        }
        Event::PeekFetched { target, result } => {
            // The worker and the explicit refresh share the fold: a
            // stale answer for a moved selection is dropped, and the
            // worker's next tick fetches the current target instead.
            let failed = result.is_err();
            let current =
                peek::resolve_target(app.snapshot.as_ref(), app.selected.as_deref(), &app.peek);
            peek::on_fetched(
                &mut app.peek,
                &target,
                result,
                current.as_ref(),
                app.home.view_width.max(1),
                app.ascii,
            );
            if failed {
                app.toast = Some(popup::Toast {
                    message: "peek unavailable".to_string(),
                    error: true,
                    ticks_left: popup::TOAST_ERR_TICKS,
                });
            }
            Vec::new()
        }
        Event::TimelineFetched {
            repo,
            number,
            result,
        } => {
            // The Log tab fold: a stale answer for a closed (or
            // repointed) popup is dropped. A miss or a failure keeps
            // the step-1 snapshot ladder with the older-data note,
            // never a blank tab and never an invented step.
            let stale = app
                .popup
                .as_ref()
                .and_then(|pop| pop.log.as_ref())
                .is_none_or(|log| log.repo != repo || log.number != number);
            if !stale {
                if let Some(log) = app.popup.as_mut().and_then(|pop| pop.log.as_mut()) {
                    log.inflight = false;
                    log.fetched_at_s = Some(app.tick_s);
                    match result {
                        Ok(doc) => {
                            log.doc = doc;
                            log.failed = log.doc.is_none();
                        }
                        Err(_) => {
                            log.failed = true;
                        }
                    }
                }
            }
            Vec::new()
        }
        Event::Resize { width, height } => {
            // The renderer learns the same size from the terminal;
            // the state mirrors it here so `Ctrl-d`/`Ctrl-u`/PgDn/PgUp
            // move half of the real screen, not the default, and so
            // the Tab cycle can skip a pane that draws no block.
            app.home.view_height = (height as usize).max(1);
            app.home.view_width = (width as usize).max(1);
            // A resize can strand focus where no block draws (120 to
            // 80 with Peek focused leaves no heavy underline until
            // `Esc`): move focus to the nearest drawn pane, probed on
            // the same lines the frame lays out. Home only: the agent
            // view always draws the peek, so a Home-layout probe must
            // never demote the focus it restores on return.
            if app.screen == Screen::Home {
                let peek = peek_probe_lines(app);
                let coloured = app.coloured();
                crate::home::ensure_focus_visible(
                    &mut app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    &peek,
                    coloured,
                );
            }
            Vec::new()
        }
    }
}

/// The version verdict: the pure compare of the reported pair
/// against the built-for pair (design 2.4).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum VersionCheck {
    /// The pair matches.
    Current,
    /// The API major moved: fleet data is refused.
    ApiMismatch {
        /// The API the server reports.
        server_api: u32,
    },
    /// The schema is newer than this binary.
    SchemaNewer {
        /// The schema the server reports.
        server_schema: u32,
    },
    /// The schema is older than this binary.
    SchemaOlder {
        /// The schema the server reports.
        server_schema: u32,
    },
}

/// Compare a version answer against the built-for pair. Pure: no
/// IO, no clock read.
pub fn check_version(doc: &VersionDoc) -> VersionCheck {
    if doc.api != BUILT_API_VERSION {
        VersionCheck::ApiMismatch {
            server_api: doc.api,
        }
    } else if doc.schema_version > BUILT_SCHEMA_VERSION {
        VersionCheck::SchemaNewer {
            server_schema: doc.schema_version,
        }
    } else if doc.schema_version < BUILT_SCHEMA_VERSION {
        VersionCheck::SchemaOlder {
            server_schema: doc.schema_version,
        }
    } else {
        VersionCheck::Current
    }
}

/// The matches the current screen can land on: the Agents screen
/// never draws needs-you rows, so `/` there jumps between agent
/// rows only and the prompt never counts an invisible hit. A
/// needs-only query on Agents moves nothing.
fn screen_hits(app: &App) -> Vec<search::Hit> {
    let hits = search::matches_for(
        app.snapshot.as_ref(),
        &app.search.query,
        app.home.fold_ended,
    );
    if app.screen == Screen::Agents {
        hits.into_iter()
            .filter(|hit| matches!(hit, search::Hit::Agent(_)))
            .collect()
    } else {
        hits
    }
}

/// Move the cursor and the selection onto one search hit: a
/// needs-you hit focuses Needs you at its index, an agent hit
/// focuses Running now at its id. Selection keys on ids, never row
/// indexes, so the jump survives refetches like every other motion.
/// A needs-you hit on the Agents screen lands nowhere: the table is
/// the one focus, and it draws no such row.
fn apply_hit(app: &mut App, hit: &search::Hit) {
    if app.screen == Screen::Agents && matches!(hit, search::Hit::Need(_)) {
        return;
    }
    match hit {
        search::Hit::Need(index) => {
            app.home.focus = crate::layout::Pane::NeedsYou;
            app.home.need_cursor = *index;
        }
        search::Hit::Agent(id) => {
            app.home.focus = crate::layout::Pane::Agents;
            app.selected = Some(id.clone());
        }
    }
}

/// Recompute the matches for the current query and jump to the first
/// one, keeping the rows exactly as the snapshot sent them. An empty
/// query (or no snapshot) jumps nowhere.
fn rejump(app: &mut App) {
    let hits = screen_hits(app);
    app.search.current = 0;
    if let Some(hit) = hits.first() {
        apply_hit(app, hit);
    }
}

/// Step the current search match forward (`n`) or back (`N`),
/// wrapping around the list. Never hides or re-sorts rows.
fn step_match(app: &mut App, forward: bool) -> Vec<Effect> {
    let hits = screen_hits(app);
    if hits.is_empty() {
        return Vec::new();
    }
    // A refetch can shrink the hit list under a kept query: clamp
    // the kept index before stepping, so the prompt never reads
    // past the list (no `(3/1)`).
    app.search.current = app.search.current.min(hits.len() - 1);
    app.search.current = if forward {
        search::next_index(hits.len(), app.search.current)
    } else {
        search::prev_index(hits.len(), app.search.current)
    };
    if let Some(hit) = hits.get(app.search.current) {
        apply_hit(app, hit);
    }
    Vec::new()
}

/// Run one submitted `:` command. A go-to with no match leaves one
/// short feedback line instead of silence; unknown commands stay
/// quiet.
fn run_command(app: &mut App, raw: &str) -> Vec<Effect> {
    match search::parse_command(raw) {
        Command::Quit => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        Command::Theme(name) => {
            // Pure over the stored pair: no environment read, so a
            // repeat `:theme auto` maps to the startup answer.
            let theme = theme::resolve_theme(&name, app.auto_theme);
            app.palette = theme::Palette::resolve(theme, app.palette.depth);
            Vec::new()
        }
        Command::Ascii => {
            app.ascii = true;
            Vec::new()
        }
        Command::Agents => {
            if app.home.focus == crate::layout::Pane::Peek {
                app.home.focus = crate::layout::Pane::Agents;
            }
            agents_view::ensure_selection(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
            );
            app.screen = Screen::Agents;
            Vec::new()
        }
        Command::Help => {
            app.home.show_help = true;
            app.home.help_scroll = 0;
            Vec::new()
        }
        Command::GoTo(query) => {
            let first = search::goto_candidates(app.snapshot.as_ref(), &query, app.home.fold_ended)
                .into_iter()
                .next();
            if let Some((id, _)) = first {
                app.selected = Some(id);
                app.home.focus = crate::layout::Pane::Agents;
                app.command.notice = None;
            } else {
                app.command.notice = Some(words::no_command_match_line(&query));
            }
            Vec::new()
        }
        Command::Unknown(_) => Vec::new(),
    }
}

/// One keystroke while the `:` line edits: `Esc` drops the line,
/// `Enter` submits it, `Backspace` deletes, and any single character
/// appends. Anything else stays quiet, except `Ctrl-C`, which always
/// quits at once.
fn update_command_key(app: &mut App, key: &str) -> Vec<Effect> {
    if key == "Ctrl-C" {
        app.quit = true;
        return vec![Effect::Quit(0)];
    }
    match key {
        "Esc" => {
            app.command.editing = false;
            app.command.buffer.clear();
            Vec::new()
        }
        "Enter" => {
            let raw = std::mem::take(&mut app.command.buffer);
            app.command.editing = false;
            run_command(app, &raw)
        }
        "Backspace" => {
            app.command.buffer.pop();
            Vec::new()
        }
        _ if key.chars().count() == 1 => {
            app.command.buffer.push_str(key);
            Vec::new()
        }
        _ => Vec::new(),
    }
}

/// One keystroke while `/` search edits: `Esc` drops the query and
/// restores the cursor and the selection to where they sat before
/// `/` opened (as vim does), `Enter` keeps the query for `n` / `N`,
/// `Backspace` deletes, and any single character appends and
/// rejumps to the first hit. Anything else stays quiet, except
/// `Ctrl-C`, which always quits at once.
fn update_search_key(app: &mut App, key: &str) -> Vec<Effect> {
    if key == "Ctrl-C" {
        app.quit = true;
        return vec![Effect::Quit(0)];
    }
    match key {
        "Esc" => {
            app.search.editing = false;
            app.search.query.clear();
            app.search.current = 0;
            let saved = std::mem::take(&mut app.search.saved);
            app.home.need_cursor = saved.need_cursor;
            app.selected = saved.selected;
            app.home.focus = saved.focus;
            Vec::new()
        }
        "Enter" => {
            app.search.editing = false;
            Vec::new()
        }
        "Backspace" => {
            app.search.query.pop();
            rejump(app);
            Vec::new()
        }
        _ if key.chars().count() == 1 => {
            app.search.query.push_str(key);
            rejump(app);
            Vec::new()
        }
        _ => Vec::new(),
    }
}

/// Open the Enter popup for the Needs-you cursor item, merging the
/// agent row when one reads. Returns the peek fetch for the agent
/// row (one `/v1/peek` call when the popup opens), like the agent
/// view does.
/// Open the Enter popup for Enter's target (a needs-you or
/// running-now row on Home). `L` (`to_log`) opens the same target
/// with the Log tab active instead of the default tab.
fn open_for_enter(app: &mut App, peek: &[Vec<crate::table::CellSeg>], to_log: bool) -> Vec<Effect> {
    // Enter opens the modal popup over a dimmed Home (ticket
    // 1553): one popup with both merged for a needs-you item
    // that has an agent row, a decision/stuck/failed popup
    // otherwise. The full-screen agent view stays one `Enter`
    // deeper from an agent popup. Limit items still focus the
    // Limits pane; everything else stays quiet.
    let mut effects = Vec::new();
    if app.screen == Screen::Home && app.home.focus == crate::layout::Pane::NeedsYou {
        match home::need_enter_target(
            app.snapshot.as_ref(),
            app.home.need_cursor,
            app.home.fold_ended,
        ) {
            home::NeedTarget::Agent(id) => {
                app.selected = Some(id.clone());
                effects = open_popup_for_need(app, Some(id));
            }
            home::NeedTarget::Limits => {
                if home::limits_takes_focus(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    peek,
                    app.coloured(),
                ) {
                    app.home.focus = crate::layout::Pane::Limits;
                }
            }
            home::NeedTarget::Detail => {
                effects = open_popup_for_need(app, None);
            }
            home::NeedTarget::None => {}
        }
    } else if app.screen == Screen::Home
        && app.home.focus == crate::layout::Pane::Agents
        && app
            .selected
            .as_deref()
            .is_some_and(|id| peek::row_for_id(app.snapshot.as_ref(), id).is_some())
    {
        app.agent_return = Screen::Home;
        effects = open_popup_for_agent(app);
    }
    if to_log {
        if let Some(pop) = app.popup.as_mut() {
            pop.tab = popup::PopupTab::Log;
            pop.scroll = 0;
        }
    }
    effects
}

fn open_popup_for_need(app: &mut App, agent_id: Option<String>) -> Vec<Effect> {
    let detail = home::need_detail_for(app.snapshot.as_ref(), app.home.need_cursor);
    let Some(detail) = detail else {
        return Vec::new();
    };
    let kind = popup::kind_for_item(&detail.kind, agent_id.is_some());
    let mut pop = popup::Popup {
        kind,
        tab: popup::initial_tab(kind),
        need_cursor: Some(app.home.need_cursor),
        need_id: Some((
            detail.kind.clone(),
            detail.ref_.clone(),
            detail.link.clone(),
        )),
        agent_id: agent_id.clone(),
        scroll: 0,
        option_idx: preselected_option(app.snapshot.as_ref(), app.home.need_cursor),
        answer_mode: popup::AnswerMode::Pick,
        answer_text: String::new(),
        draft_restored: false,
        help_in_popup: false,
        gone_announced: false,
        log: None,
    };
    // A decision with no agent row still keeps its identity for the
    // gone check and the yank; an agent row additionally keys peek.
    // A stale standalone help overlay never rides under the popup:
    // `?` inside the popup shows help in place of it instead.
    if agent_id.is_none() {
        pop.agent_id = None;
    }
    app.home.show_help = false;
    pop.log = log_target_for_need(&detail.ref_, app.snapshot.as_ref(), agent_id.as_deref());
    app.popup = Some(pop);
    let mut effects = peek_fetch_for_popup(app);
    effects.extend(timeline_fetch_for_popup(app));
    effects
}

/// Open the Enter popup for the selected Running now row.
fn open_popup_for_agent(app: &mut App) -> Vec<Effect> {
    let id = app.selected.clone().filter(|id| !id.is_empty());
    let Some(id) = id else {
        return Vec::new();
    };
    // A stale standalone help overlay never rides under the
    // popup: `?` inside the popup shows help in place of it instead.
    app.home.show_help = false;
    let log = log_target_for_agent(app.snapshot.as_ref(), &id);
    app.popup = Some(popup::Popup {
        kind: popup::PopupKind::Agent,
        tab: popup::initial_tab(popup::PopupKind::Agent),
        need_cursor: None,
        need_id: None,
        agent_id: Some(id),
        scroll: 0,
        option_idx: 0,
        answer_mode: popup::AnswerMode::Pick,
        answer_text: String::new(),
        draft_restored: false,
        help_in_popup: false,
        gone_announced: false,
        log,
    });
    let mut effects = peek_fetch_for_popup(app);
    effects.extend(timeline_fetch_for_popup(app));
    effects
}

/// Open the Enter popup for an Agents screen row (ticket 1568):
/// an agent row opens the popup, and `Enter` inside it opens the
/// full-screen agent view. `L` (`to_log`) opens the same popup
/// with the Log tab active.
fn open_for_agent_row(app: &mut App, to_log: bool) -> Vec<Effect> {
    if app
        .selected
        .as_deref()
        .is_some_and(|id| peek::row_for_id(app.snapshot.as_ref(), id).is_some())
    {
        app.agent_return = Screen::Agents;
        let effects = open_popup_for_agent(app);
        if to_log {
            if let Some(pop) = app.popup.as_mut() {
                pop.tab = popup::PopupTab::Log;
                pop.scroll = 0;
            }
        }
        return effects;
    }
    Vec::new()
}

/// The one peek fetch for a popup showing an agent row: the row's
/// ticket repo and number plus its role, so a worker and a reviewer
/// on one ticket address different peeks.
fn peek_fetch_for_popup(app: &App) -> Vec<Effect> {
    let id = app.popup.as_ref().and_then(|pop| pop.agent_id.clone());
    let Some(id) = id else {
        return Vec::new();
    };
    let Some(doc) = app.snapshot.as_ref() else {
        return Vec::new();
    };
    let Some(row) = peek::row_for_id(Some(doc), &id) else {
        return Vec::new();
    };
    let (repo, number) = match row.repo.as_deref().zip(row.number) {
        Some((repo, number)) => (repo.to_string(), number),
        None => return Vec::new(),
    };
    vec![Effect::FetchPeek {
        id,
        repo,
        number,
        role: row.role.clone(),
    }]
}

/// The Log tab ticket for a needs-you popup: the item's
/// `repo#number` ref when it parses, else the merged agent row's
/// repo and number. `None` when neither names a ticket, so the tab
/// reads `no log yet` instead of another ticket's ladder.
fn log_target_for_need(
    ref_: &str,
    snapshot: Option<&Snapshot>,
    agent_id: Option<&str>,
) -> Option<popup::LogState> {
    if let Some((repo, number)) = crate::logtab::parse_ref(ref_) {
        return Some(popup::LogState {
            repo,
            number,
            ..Default::default()
        });
    }
    let id = agent_id?;
    log_target_for_agent(snapshot, id)
}

/// The Log tab ticket for an agent popup: the row's repo and
/// number, resolved to the snapshot ticket's full repo spelling
/// when one reads (agent rows carry a short or aliased spelling
/// while the ticket files the full one, and the fetch needs the
/// full spelling). `None` when the row names none, so the tab
/// reads `no log yet`.
fn log_target_for_agent(snapshot: Option<&Snapshot>, id: &str) -> Option<popup::LogState> {
    let row = peek::row_for_id(snapshot, id)?;
    let (repo, number) = row.repo.as_deref().zip(row.number)?;
    let repo = snapshot
        .and_then(|doc| {
            crate::logtab::ticket_repo_for_agent(
                doc,
                repo,
                row.project.as_deref().unwrap_or(""),
                number,
            )
        })
        .unwrap_or_else(|| repo.to_string());
    Some(popup::LogState {
        repo,
        number,
        ..Default::default()
    })
}

/// The one timeline fetch for a popup naming a ticket: the Log
/// tab's repo and number, so the worker fetches while the popup is
/// open and the fold keys on the same target. Marks the fetch in
/// flight, so the beat paces from the fold instead of doubling an
/// open with the next tick. Stamps the generation the fetch goes
/// out under: the fold keeps it, so a snapshot regeneration
/// mid-flight reads as a newer generation (and refetches) instead
/// of silently adopting a stale document as current.
fn timeline_fetch_for_popup(app: &mut App) -> Vec<Effect> {
    let Some(log) = app.popup.as_mut().and_then(|pop| pop.log.as_mut()) else {
        return Vec::new();
    };
    if log.inflight {
        return Vec::new();
    }
    log.inflight = true;
    log.etag = app.etag.clone();
    vec![Effect::FetchTimeline {
        repo: log.repo.clone(),
        number: log.number,
    }]
}

/// Whether the Log tab wants a (re)fetch: a newer snapshot
/// generation refetches at once, otherwise at most every 10 s.
/// Retries after a failed fetch pace like refreshes instead of
/// hammering the route every tick. Never
/// while a fetch is in flight: the fold restarts the pace. Never
/// with no snapshot: the ladder needs the ticket row, so a cold
/// popup never spends a fetch.
fn log_fetch_due(app: &App, now_s: u64) -> bool {
    if app.snapshot.is_none() {
        return false;
    }
    let Some(log) = app.popup.as_ref().and_then(|pop| pop.log.as_ref()) else {
        return false;
    };
    if log.inflight {
        return false;
    }
    if log.etag != app.etag {
        return true;
    }
    match log.fetched_at_s {
        Some(fetched) => now_s.saturating_sub(fetched) >= 10,
        None => true,
    }
}

/// The pre-selected Decision option: the recommended one when the
/// server marks exactly one, else the first.
fn preselected_option(snapshot: Option<&Snapshot>, cursor: usize) -> usize {
    let Some(doc) = snapshot else {
        return 0;
    };
    let items = home::needs_items(doc);
    let Some(item) = items.get(cursor) else {
        return 0;
    };
    item.options
        .iter()
        .position(|opt| opt.recommended == Some(true))
        .unwrap_or(0)
}

/// The written `Options:` block numbers on the shown Decision, for
/// the answer rows (options first, then discuss, then own-answer).
fn popup_option_numbers(app: &App) -> Vec<usize> {
    let Some(pop) = app.popup.as_ref() else {
        return Vec::new();
    };
    if pop.kind != popup::PopupKind::Decision {
        return Vec::new();
    }
    popup::popup_item(app.snapshot.as_ref(), pop)
        .map(|item| popup::decision_option_numbers(&item))
        .unwrap_or_default()
}

/// The answer rows for the open Decision popup.
fn popup_answer_rows(app: &App) -> Vec<popup::AnswerRow> {
    popup::answer_rows(&popup_option_numbers(app))
}

/// The shown Decision item's labels, for the risky confirm screen.
fn popup_decision_labels(app: &App) -> Vec<String> {
    let Some(pop) = app.popup.as_ref() else {
        return Vec::new();
    };
    popup::popup_item(app.snapshot.as_ref(), pop)
        .map(|item| item.labels.clone())
        .unwrap_or_default()
}

/// Whether the open Decision popup names a live agent row.
fn popup_has_agent(app: &App) -> bool {
    let Some(id) = app.popup.as_ref().and_then(|pop| pop.agent_id.clone()) else {
        return false;
    };
    peek::row_for_id(app.snapshot.as_ref(), &id).is_some()
}

/// Whether the open popup is a Decision on its Summary tab: only
/// there do the answer rows, the confirm line and the text box read.
fn on_decision_summary(app: &App) -> bool {
    app.popup.as_ref().is_some_and(|pop| {
        pop.kind == popup::PopupKind::Decision && pop.tab == popup::PopupTab::Summary
    })
}

/// Whether a post is in flight for the ticket the popup shows: the
/// chrome and the key guard read this one helper, so the two can
/// never disagree about what still acts mid-send.
pub(crate) fn answer_sending_for_popup(app: &App) -> bool {
    let pop = match app.popup.as_ref() {
        Some(pop) => pop,
        None => return false,
    };
    let shown = popup::popup_item(app.snapshot.as_ref(), pop).and_then(|item| item.ref_);
    app.answer_inflight.as_ref().is_some_and(|pending| {
        shown
            .as_deref()
            .is_some_and(|reference| reference == pending.reference)
    })
}

/// The send refusal for this screen, with its sentence: dead
/// servers, failed direct reads and stale reads refuse, everything
/// else answers. One function, so the key handler and the plain
/// path can never disagree.
pub fn refusal_for(app: &App) -> Option<(popup::AnswerRefusal, String)> {
    let age_s = app.footer_age().unwrap_or(0);
    if let Some(Footer::BadSnapshot { age_s, detail, .. }) = &app.footer {
        let refusal = popup::AnswerRefusal::BadSnapshot {
            age_s: *age_s,
            detail: detail.clone(),
        };
        let sentence = words::answer_refused_bad_snapshot(*age_s, detail);
        return Some((refusal, sentence));
    }
    let down = matches!(
        &app.footer,
        Some(Footer::Down { .. }) | Some(Footer::DirectError { .. })
    );
    let refusal = popup::answer_guard(down, age_s)?;
    let sentence = match &refusal {
        popup::AnswerRefusal::Down { age_s } => match &app.footer {
            // A failed direct read names what failed, never a
            // server: the fleet path holds no server to be down.
            Some(Footer::DirectError { detail, .. }) => {
                words::answer_refused_direct(&crate::render::clean(detail), *age_s)
            }
            _ => words::answer_refused_down(*age_s),
        },
        // `answer_guard` never builds this variant (the early
        // return above owns every bad-snapshot footer), so the arm
        // carries the stored detail instead of an empty reason.
        popup::AnswerRefusal::BadSnapshot { age_s, detail } => {
            words::answer_refused_bad_snapshot(*age_s, detail)
        }
        popup::AnswerRefusal::Stale { age_s } => words::answer_refused_stale(*age_s),
    };
    Some((refusal, sentence))
}

/// Toast one error line on the popup: a new toast replaces the old,
/// never a queue.
fn toast_error(app: &mut App, message: String) {
    app.toast = Some(popup::Toast {
        message,
        error: true,
        ticks_left: popup::TOAST_ERR_TICKS,
    });
}

/// Build and issue one answer send: the guard first, then the argv
/// (argv only, never a shell string). The fold matches the answer
/// against the stored in-flight send.
fn answer_send(
    app: &mut App,
    option: Option<usize>,
    message: Option<String>,
    discuss: bool,
) -> Vec<Effect> {
    if let Some((_, sentence)) = refusal_for(app) {
        toast_error(app, sentence);
        return Vec::new();
    }
    let Some(pop) = app.popup.as_ref() else {
        return Vec::new();
    };
    let reference = popup::popup_item(app.snapshot.as_ref(), pop)
        .and_then(|item| item.ref_.clone())
        .unwrap_or_default();
    if reference.is_empty() {
        toast_error(app, words::NEED_GONE.to_string());
        return Vec::new();
    }
    let message = message
        .map(|text| text.trim().to_string())
        .filter(|text| !text.is_empty());
    let Some(argv) =
        crate::answer_run::answer_argv(&reference, option, message.as_deref(), discuss)
    else {
        toast_error(app, words::CANNOT_ANSWER_HERE.to_string());
        return Vec::new();
    };
    // The send scopes to the connected server's ops root, never the
    // TUI's own working directory; an old server sends bare. The
    // fold reuses the same root, so it is stored on the in-flight
    // send beside the argv it scoped.
    let ops_root = crate::answer_run::snapshot_ops_root(app.snapshot.as_ref()).map(str::to_string);
    let argv = crate::answer_run::with_specific_root(argv, ops_root.as_deref());
    let seq = app.answer_seq;
    app.answer_seq = app.answer_seq.wrapping_add(1);
    app.answer_inflight = Some(AnswerInflight {
        seq,
        reference: reference.clone(),
        option,
        message: message.clone(),
        discuss,
        has_agent: popup_has_agent(app),
        ops_root,
    });
    // A typed send keeps its draft until the post lands; an option
    // send keeps whatever the box holds for the failure path.
    if !app
        .popup
        .as_ref()
        .map(|pop| pop.answer_text.trim().is_empty())
        .unwrap_or(true)
    {
        // The box saves every keystroke, but a send typed before the
        // first fold still needs its words kept if the post fails.
        let text = app
            .popup
            .as_ref()
            .map(|pop| pop.answer_text.clone())
            .unwrap_or_default();
        return vec![
            Effect::DraftSave {
                reference,
                kind: draft_kind_for_send(discuss),
                text,
            },
            Effect::RunAnswer { seq, argv },
        ];
    }
    vec![Effect::RunAnswer { seq, argv }]
}

/// The draft kind for a box target: discuss keeps the question
/// draft, the own-answer box the answer draft. The note box keeps
/// no draft file: the confirm line is its only home.
fn draft_kind_for_target(target: popup::EditTarget) -> Option<crate::drafts::DraftKind> {
    match target {
        popup::EditTarget::Discuss => Some(crate::drafts::DraftKind::Discuss),
        popup::EditTarget::Own => Some(crate::drafts::DraftKind::Answer),
        popup::EditTarget::Note { .. } => None,
    }
}

/// Open the discuss or own-answer box for the shown Decision: fresh
/// buffer, then the kept draft loads over it when one waits.
fn open_answer_box(app: &mut App, target: popup::EditTarget) -> Vec<Effect> {
    let kind = match draft_kind_for_target(target) {
        Some(kind) => kind,
        None => return open_note_box(app, target),
    };
    let Some(pop) = app.popup.as_mut() else {
        return Vec::new();
    };
    let reference = popup::popup_item(app.snapshot.as_ref(), pop)
        .and_then(|item| item.ref_.clone())
        .unwrap_or_default();
    if reference.is_empty() {
        return Vec::new();
    }
    if let Some(pop) = app.popup.as_mut() {
        pop.answer_mode = popup::AnswerMode::Edit { target };
        pop.answer_text.clear();
        pop.draft_restored = false;
    }
    vec![Effect::DraftLoad { reference, kind }]
}

/// Open the note box for a picked option: the confirm line's note
/// (when one reads) pre-fills the buffer, and `Enter` keeps it on
/// the confirm line. Notes keep no draft file, so no load goes out.
fn open_note_box(app: &mut App, target: popup::EditTarget) -> Vec<Effect> {
    let popup::EditTarget::Note { number } = target else {
        return Vec::new();
    };
    let note = match app.popup.as_ref().map(|pop| pop.answer_mode.clone()) {
        Some(popup::AnswerMode::Confirm {
            number: shown,
            note,
        }) if shown == number => note.unwrap_or_default(),
        _ => String::new(),
    };
    if let Some(pop) = app.popup.as_mut() {
        pop.answer_mode = popup::AnswerMode::Edit { target };
        pop.answer_text = note;
        pop.draft_restored = false;
    }
    Vec::new()
}

/// One pasted block into the open answer box: the text lands
/// literally (newlines included, carriage returns folded), cleaned
/// and capped exactly like typed keys, so a paste can never send or
/// fire a key. Notes insert the same way but save no draft file.
fn paste_into_answer_box(app: &mut App, target: popup::EditTarget, pasted: &str) -> Vec<Effect> {
    let text = pasted.replace("\r\n", "\n").replace('\r', "\n");
    if let Some(pop) = app.popup.as_mut() {
        pop.answer_text.push_str(&text);
        pop.answer_text = crate::answer_run::cap_answer_text(
            &crate::answer_run::clean_answer_text(&pop.answer_text.clone()),
        );
    }
    let Some(kind) = draft_kind_for_target(target) else {
        return Vec::new();
    };
    let reference = app
        .popup
        .as_ref()
        .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
        .and_then(|item| item.ref_.clone())
        .unwrap_or_default();
    if reference.is_empty() {
        return Vec::new();
    }
    let text = app
        .popup
        .as_ref()
        .map(|pop| pop.answer_text.clone())
        .unwrap_or_default();
    vec![Effect::DraftSave {
        reference,
        kind,
        text,
    }]
}

/// Save the open box buffer as its kind's draft: every edit saves,
/// so a closed terminal keeps what was typed. Notes keep no file.
fn save_open_box(app: &mut App, target: popup::EditTarget) -> Vec<Effect> {
    let Some(kind) = draft_kind_for_target(target) else {
        return Vec::new();
    };
    let reference = app
        .popup
        .as_ref()
        .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
        .and_then(|item| item.ref_.clone())
        .unwrap_or_default();
    if reference.is_empty() {
        return Vec::new();
    }
    let text = app
        .popup
        .as_ref()
        .map(|pop| pop.answer_text.clone())
        .unwrap_or_default();
    vec![Effect::DraftSave {
        reference,
        kind,
        text,
    }]
}

/// One bracketed paste: the text lands literally (newlines
/// included) in whatever typed-text mode reads (the answer or
/// note box, the `:` line, or the `/` search) and nowhere else, so
/// a paste can never send an answer or fire a key. Box text cleans
/// and caps like typed keys; the command and search buffers take
/// the text as typed.
fn paste_text(app: &mut App, text: String) -> Vec<Effect> {
    if app.command.editing {
        app.command.buffer.push_str(&text);
        return Vec::new();
    }
    if app.search.editing {
        app.search.query.push_str(&text);
        rejump(app);
        return Vec::new();
    }
    let target = match app.popup.as_ref().map(|pop| pop.answer_mode.clone()) {
        Some(popup::AnswerMode::Edit { target })
            if on_decision_summary(app)
                && !app.popup.as_ref().is_some_and(|pop| pop.help_in_popup) =>
        {
            target
        }
        _ => return Vec::new(),
    };
    paste_into_answer_box(app, target, &text)
}

/// One keystroke while a Decision text box edits: printable chars
/// append (cleaned and capped), `Backspace` deletes, `Alt-Enter`
/// breaks the line, `Enter`/`Ctrl-Enter` moves to the confirm line,
/// `Esc` keeps the draft and steps back to the rows (the note box
/// keeps its words on the confirm line instead). Every edit saves
/// the draft, so a closed terminal keeps what was typed.
fn update_answer_box_key(app: &mut App, key: &str) -> Vec<Effect> {
    let target = match app.popup.as_ref().map(|pop| pop.answer_mode.clone()) {
        Some(popup::AnswerMode::Edit { target }) => target,
        _ => return Vec::new(),
    };
    let discuss = matches!(target, popup::EditTarget::Discuss);
    if let popup::EditTarget::Note { number } = target {
        return update_note_box_key(app, number, key);
    }
    let reference = app
        .popup
        .as_ref()
        .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
        .and_then(|item| item.ref_.clone())
        .unwrap_or_default();
    match key {
        "Esc" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_mode = popup::AnswerMode::Pick;
            }
            if reference.is_empty() {
                return Vec::new();
            }
            let text = app
                .popup
                .as_ref()
                .map(|pop| pop.answer_text.clone())
                .unwrap_or_default();
            if text.trim().is_empty() {
                return Vec::new();
            }
            save_open_box(app, target)
        }
        "Enter" | "Ctrl-Enter" => {
            let text = app
                .popup
                .as_ref()
                .map(|pop| pop.answer_text.clone())
                .unwrap_or_default();
            if text.trim().is_empty() && !discuss {
                toast_error(
                    app,
                    "korapy answer needs an option number or -m/--message".to_string(),
                );
                return Vec::new();
            }
            let labels = popup_decision_labels(app);
            if popup::is_risky(&labels) {
                if let Some(pop) = app.popup.as_mut() {
                    pop.answer_mode = popup::AnswerMode::ConfirmRisky {
                        labels: popup::risky_labels(&labels),
                        option: None,
                        message: Some(text.clone()),
                        discuss,
                    };
                }
                return Vec::new();
            }
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_mode = popup::AnswerMode::ConfirmTyped { discuss };
            }
            Vec::new()
        }
        "Alt-Enter" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.push('\n');
                pop.answer_text = crate::answer_run::cap_answer_text(
                    &crate::answer_run::clean_answer_text(&pop.answer_text.clone()),
                );
            }
            save_open_box(app, target)
        }
        "Backspace" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.pop();
            }
            save_open_box(app, target)
        }
        "Ctrl-C" => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        _ if crate::answer_run::is_box_char(key) => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.push_str(key);
                pop.answer_text = crate::answer_run::cap_answer_text(
                    &crate::answer_run::clean_answer_text(&pop.answer_text.clone()),
                );
            }
            save_open_box(app, target)
        }
        _ => Vec::new(),
    }
}

/// One keystroke while a note box edits: like the answer box, but
/// the words land on the confirm line (`Enter` keeps them there,
/// `Esc` keeps them too) and no draft file is ever written. The
/// buffer clears on every exit, so the note never leaks into a
/// later draft save.
fn update_note_box_key(app: &mut App, number: usize, key: &str) -> Vec<Effect> {
    match key {
        "Esc" | "Enter" | "Ctrl-Enter" => {
            let text = app
                .popup
                .as_ref()
                .map(|pop| pop.answer_text.clone())
                .unwrap_or_default();
            let note = (!text.trim().is_empty()).then_some(text);
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_mode = popup::AnswerMode::Confirm { number, note };
                pop.answer_text.clear();
            }
            Vec::new()
        }
        "Alt-Enter" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.push('\n');
                pop.answer_text = crate::answer_run::cap_answer_text(
                    &crate::answer_run::clean_answer_text(&pop.answer_text.clone()),
                );
            }
            Vec::new()
        }
        "Backspace" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.pop();
            }
            Vec::new()
        }
        "Ctrl-C" => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        _ if crate::answer_run::is_box_char(key) => {
            if let Some(pop) = app.popup.as_mut() {
                pop.answer_text.push_str(key);
                pop.answer_text = crate::answer_run::cap_answer_text(
                    &crate::answer_run::clean_answer_text(&pop.answer_text.clone()),
                );
            }
            Vec::new()
        }
        _ => Vec::new(),
    }
}

/// The URL the popup's `y` yanks: the shown ticket URL when one
/// reads, else the snapshot route under the polled address.
fn popup_yank_url(app: &App) -> Option<String> {
    let pop = app.popup.as_ref()?;
    if let Some((kind, ref_, link)) = pop.need_id.clone() {
        let detail = home::NeedDetail { kind, ref_, link };
        return home::need_link_for(app.snapshot.as_ref(), &detail, &app.server_addr);
    }
    // A pure agent popup names no needs-you item: yank the ticket's
    // dashboard route under the polled address, so `y` always yanks
    // the URL and never sends.
    let id = pop.agent_id.clone()?;
    let doc = app.snapshot.as_ref()?;
    let row = peek::row_for_id(Some(doc), &id)?;
    let (repo, number) = row.repo.as_deref().zip(row.number)?;
    Some(words::dashboard_url(
        &app.server_addr,
        &format!("#/t/{repo}/{number}"),
    ))
}

/// The reference the popup's `Y` yanks: the shown item's
/// `repo#number` ref, else the agent row's ticket ref. `None` when
/// the popup names no ticket, so `Y` flashes instead of yanking an
/// invented reference.
fn popup_yank_ref(app: &App) -> Option<String> {
    let pop = app.popup.as_ref()?;
    if let Some((_, ref_, _)) = pop.need_id.clone() {
        if !ref_.is_empty() {
            return Some(crate::render::clean(&ref_));
        }
    }
    let id = pop.agent_id.clone()?;
    let doc = app.snapshot.as_ref()?;
    let row = peek::row_for_id(Some(doc), &id)?;
    let reference = crate::home::ticket_ref(row);
    (reference != words::NO_TICKET).then(|| crate::render::clean(&reference))
}

/// One keystroke while the Enter popup is open: the popup is modal,
/// so keys never reach the Home table. `Tab`/`Shift-Tab` switch
/// tabs; on a Decision Summary `j`/`k` walk the answer rows (options,
/// discuss, own-answer) and `1`–`9` pick an option, `d`/`o` open the
/// text boxes; `Enter` chooses (the confirm line sends through
/// `korapy answer`, opening the full agent view on an agent popup);
/// the risky confirm screen never sends; `Esc` steps back
/// (confirm line, box with the draft kept, help in place, closed);
/// `q` closes; `r` refetches; `?` shows help in place with `Esc` back
/// to the popup.
fn update_popup_key(app: &mut App, key: &str) -> Vec<Effect> {
    let count = app.keys.count.take().unwrap_or(1).max(1) as usize;
    if app.popup.is_none() {
        return Vec::new();
    }
    // While a Decision text box edits, every key but the box verbs
    // types: `q` and `?` are text there, not popup verbs.
    let box_open = on_decision_summary(app)
        && matches!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Edit { .. })
        )
        && !app.popup.as_ref().is_some_and(|pop| pop.help_in_popup);
    if box_open {
        return update_answer_box_key(app, key);
    }
    // On a Decision confirm line only the send, the step back and
    // the note key act (`Ctrl-C` still quits through the global
    // arm): without bracketed paste a terminal leaks pasted text as
    // keystrokes, and no stray `y`, `q` or `k` may copy, close or
    // move from an armed confirm. Every `Enter` is debounced at the
    // send, so nothing here can double-send. Once the post is out
    // the note key stays quiet too: the send already ran without
    // `--message`, so a late note would read as kept on screen
    // while the worker never sees it.
    let confirm_armed = on_decision_summary(app)
        && matches!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm { .. })
                | Some(popup::AnswerMode::ConfirmTyped { .. })
                | Some(popup::AnswerMode::ConfirmRisky { .. })
        );
    if confirm_armed {
        let sending = answer_sending_for_popup(app);
        let note_key = key == "m" && !sending;
        if !matches!(key, "Enter" | "Esc" | "Ctrl-C") && !note_key {
            return Vec::new();
        }
    }
    let pop = match app.popup.as_mut() {
        Some(pop) => pop,
        None => return Vec::new(),
    };
    match key {
        "Esc" => {
            // `Esc` steps back: help in place returns to the popup,
            // the confirm line and the text box (draft kept) return
            // to the rows, else the popup closes.
            if pop.help_in_popup {
                pop.help_in_popup = false;
                return Vec::new();
            }
            if on_decision_summary(app) {
                let mode = app.popup.as_ref().map(|pop| pop.answer_mode.clone());
                // The draft kind stepping back keeps: only the two
                // boxes keep files, so the confirm line's kind reads
                // from the mode it leaves (never from the Pick it
                // lands on, whose kind is unknown).
                let save_kind = match &mode {
                    Some(popup::AnswerMode::ConfirmTyped { discuss }) => {
                        Some(draft_kind_for_send(*discuss))
                    }
                    Some(popup::AnswerMode::ConfirmRisky { discuss, .. }) => {
                        Some(draft_kind_for_send(*discuss))
                    }
                    Some(popup::AnswerMode::Edit { target }) => draft_kind_for_target(*target),
                    _ => None,
                };
                match mode {
                    Some(popup::AnswerMode::Pick) | None => {
                        app.popup = None;
                    }
                    Some(
                        popup::AnswerMode::Confirm { .. }
                        | popup::AnswerMode::ConfirmTyped { .. }
                        | popup::AnswerMode::ConfirmRisky { .. },
                    ) => {
                        if let Some(pop) = app.popup.as_mut() {
                            pop.answer_mode = popup::AnswerMode::Pick;
                        }
                    }
                    Some(popup::AnswerMode::Edit { .. }) => {
                        if let Some(pop) = app.popup.as_mut() {
                            pop.answer_mode = popup::AnswerMode::Pick;
                        }
                    }
                }
                // An `Esc` out of the box keeps the draft: the box
                // already saved every keystroke, and re-saving here
                // covers a box left before the first fold. The note
                // box keeps no file: its words already sit on the
                // confirm line it steps back to.
                if matches!(
                    app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                    Some(popup::AnswerMode::Pick)
                ) {
                    let reference = app
                        .popup
                        .as_ref()
                        .and_then(|pop| popup::popup_item(app.snapshot.as_ref(), pop))
                        .and_then(|item| item.ref_.clone())
                        .unwrap_or_default();
                    let text = app
                        .popup
                        .as_ref()
                        .map(|pop| pop.answer_text.clone())
                        .unwrap_or_default();
                    if !reference.is_empty() && !text.trim().is_empty() {
                        if let Some(kind) = save_kind {
                            return vec![Effect::DraftSave {
                                reference,
                                kind,
                                text,
                            }];
                        }
                    }
                }
                return Vec::new();
            }
            app.popup = None;
            return Vec::new();
        }
        "q" => {
            app.popup = None;
            return Vec::new();
        }
        "?" => {
            pop.help_in_popup = true;
            return Vec::new();
        }
        _ => {}
    }
    // While `?` help shows in place of the popup only `Esc` (back
    // to the popup), `q` (close) and `?` act: every other key must
    // not move the option or scroll behind the help. `Esc`, `q`
    // and `?` already returned above.
    if app.popup.as_ref().is_some_and(|p| p.help_in_popup) {
        return Vec::new();
    }
    let pop = match app.popup.as_mut() {
        Some(pop) => pop,
        None => return Vec::new(),
    };
    match key {
        "Ctrl-C" => {
            app.quit = true;
            return vec![Effect::Quit(0)];
        }
        "Tab" => {
            pop.tab = popup::next_tab(pop.tab);
            // A following Peek tab opens at the tail (newest entry
            // visible under `following`); every other tab opens at
            // the top. The parked offset resolves at draw time, so a
            // fetch still in flight lands on the tail too.
            if pop.tab == popup::PopupTab::Peek
                && crate::peek::peek_tab_following(
                    &app.peek,
                    app.snapshot.as_ref(),
                    pop.agent_id.as_deref(),
                )
            {
                pop.scroll = popup::TAIL_SCROLL;
            } else {
                pop.scroll = 0;
            }
            return Vec::new();
        }
        "Shift-Tab" => {
            pop.tab = popup::prev_tab(pop.tab);
            // Same tail park as `Tab`: the two keys share the tab
            // cycle, so they share the opening offset too.
            if pop.tab == popup::PopupTab::Peek
                && crate::peek::peek_tab_following(
                    &app.peek,
                    app.snapshot.as_ref(),
                    pop.agent_id.as_deref(),
                )
            {
                pop.scroll = popup::TAIL_SCROLL;
            } else {
                pop.scroll = 0;
            }
            return Vec::new();
        }
        "y" => {
            // `y` stays quiet on an armed confirm (the guard above
            // already returned): it only yanks here.
            // A send that found no `korapy` on PATH showed its exact
            // command to yank instead: while that toast still shows,
            // `y` yanks the scoped command, not the ticket URL. A
            // refused post on a project-less decision shows the
            // cannot-answer words instead, and `y` yanks the ticket
            // URL it stashed beside that toast.
            if let Some(yanked) = app.answer_yank.clone() {
                if app.toast.as_ref().is_some_and(|toast| {
                    toast.message == yanked
                        || Some(toast.message.as_str()) == app.answer_shown.as_deref()
                        || words::is_cannot_answer_here(&toast.message)
                }) {
                    return vec![Effect::Yank(yanked)];
                }
            }
            return match popup_yank_url(app) {
                Some(url) => vec![Effect::Yank(url)],
                None => {
                    app.toast = Some(popup::Toast {
                        message: words::NOTHING_TO_YANK.to_string(),
                        error: true,
                        ticks_left: popup::TOAST_ERR_TICKS,
                    });
                    Vec::new()
                }
            };
        }
        "r" => {
            app.arm_retry();
            let mut effects = vec![Effect::FetchSnapshot];
            effects.extend(peek_fetch_for_popup(app));
            effects.extend(timeline_fetch_for_popup(app));
            app.toast = Some(popup::Toast {
                message: "refetching".to_string(),
                error: false,
                ticks_left: popup::TOAST_OK_TICKS,
            });
            return effects;
        }
        "L" => {
            // `L` jumps straight to the Log tab from any tab.
            if let Some(pop) = app.popup.as_mut() {
                pop.tab = popup::PopupTab::Log;
                pop.scroll = 0;
            }
            return timeline_fetch_for_popup(app);
        }
        "Y" => {
            return match popup_yank_ref(app) {
                Some(reference) => vec![Effect::Yank(reference)],
                None => {
                    app.toast = Some(popup::Toast {
                        message: words::NOTHING_TO_YANK.to_string(),
                        error: true,
                        ticks_left: popup::TOAST_ERR_TICKS,
                    });
                    Vec::new()
                }
            };
        }
        _ => {}
    }
    // Answer rows while a Decision shows its Summary: digits pick an
    // option row (`1`–`9`), `d` opens discuss, `o` the own-answer
    // box. Picking shows the confirm line; `Enter` sends from there.
    // While a post is in flight every key that opens an input or
    // arms a send stays quiet: the screen already says `sending...`
    // and a second answer would be swallowed as a duplicate.
    if on_decision_summary(app)
        && app.popup.as_ref().is_some_and(|pop| {
            matches!(
                pop.answer_mode,
                popup::AnswerMode::Pick | popup::AnswerMode::Confirm { .. }
            )
        })
    {
        if answer_sending_for_popup(app)
            && (key == "d"
                || key == "o"
                || key == "m"
                || (key.len() == 1 && key.bytes().all(|b| b.is_ascii_digit())))
        {
            return Vec::new();
        }
        if key.len() == 1 && key.bytes().all(|b| b.is_ascii_digit()) {
            if let Some(digit) = key.chars().next() {
                let rows = popup_answer_rows(app);
                if let Some(index) = rows
                    .iter()
                    .position(|row| popup::answer_row_key(row) == Some(digit))
                {
                    if let popup::AnswerRow::Option { number } = rows[index] {
                        let labels = popup_decision_labels(app);
                        let risky = popup::is_risky(&labels);
                        if let Some(pop) = app.popup.as_mut() {
                            pop.option_idx = index;
                            if risky {
                                pop.answer_mode = popup::AnswerMode::ConfirmRisky {
                                    labels: popup::risky_labels(&labels),
                                    option: Some(number),
                                    message: None,
                                    discuss: false,
                                };
                            } else {
                                pop.answer_mode = popup::AnswerMode::Confirm { number, note: None };
                            }
                        }
                    }
                }
            }
            return Vec::new();
        }
        if key == "d" {
            return open_answer_box(app, popup::EditTarget::Discuss);
        }
        if key == "o" {
            return open_answer_box(app, popup::EditTarget::Own);
        }
        // A note rides with the pick: `m` on the confirm line opens
        // the note box, sent as the pick plus `--message`. On the
        // rows `m` does nothing, and once the post is out the guard
        // above already swallowed it.
        if key == "m" {
            if let Some(popup::AnswerMode::Confirm { number, .. }) =
                app.popup.as_ref().map(|pop| pop.answer_mode.clone())
            {
                return open_answer_box(app, popup::EditTarget::Note { number });
            }
            return Vec::new();
        }
    }
    // The scroll ceiling of the last drawn box: `G` lands on the
    // real bottom offset and every motion clamps into it, so `G`
    // then `k` moves up one line instead of sticking on a huge
    // unclamped offset the draw silently clips.
    let scroll_max = {
        let ascii = crate::theme::resolve_ascii(app.ascii, app.ascii, app.auto_ascii);
        crate::render::popup_max_scroll(app, ascii, app.home.view_width, app.home.view_height)
    };
    match key {
        "j" | "Down" => {
            // On a Decision Summary the arrows walk the answer rows
            // (options, discuss, own-answer); anywhere else they
            // scroll the body.
            if on_decision_summary(app)
                && app
                    .popup
                    .as_ref()
                    .is_some_and(|pop| matches!(pop.answer_mode, popup::AnswerMode::Pick))
            {
                let rows = popup_answer_rows(app).len();
                if let Some(pop) = app.popup.as_mut() {
                    if rows > 0 {
                        pop.option_idx = (pop.option_idx + count).min(rows.saturating_sub(1));
                        return Vec::new();
                    }
                }
            }
            if let Some(pop) = app.popup.as_mut() {
                // A parked tail resolves first, so descending
                // from the tail stays on the tail.
                pop.scroll = popup::resolve_scroll(pop.scroll, scroll_max)
                    .saturating_add(count)
                    .min(scroll_max);
            }
            Vec::new()
        }
        "k" | "Up" => {
            if on_decision_summary(app)
                && app
                    .popup
                    .as_ref()
                    .is_some_and(|pop| matches!(pop.answer_mode, popup::AnswerMode::Pick))
                && !popup_answer_rows(app).is_empty()
            {
                if let Some(pop) = app.popup.as_mut() {
                    pop.option_idx = pop.option_idx.saturating_sub(count);
                }
                return Vec::new();
            }
            if let Some(pop) = app.popup.as_mut() {
                // A parked tail resolves first, so climbing from
                // the tail moves up one line instead of sticking
                // on an unclamped huge offset.
                pop.scroll = popup::resolve_scroll(pop.scroll, scroll_max)
                    .saturating_sub(count)
                    .min(scroll_max);
            }
            Vec::new()
        }
        "Ctrl-d" | "PgDn" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.scroll = popup::resolve_scroll(pop.scroll, scroll_max)
                    .saturating_add(10 * count)
                    .min(scroll_max);
            }
            Vec::new()
        }
        "Ctrl-u" | "PgUp" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.scroll = popup::resolve_scroll(pop.scroll, scroll_max)
                    .saturating_sub(10 * count)
                    .min(scroll_max);
            }
            Vec::new()
        }
        "g" | "gg" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.scroll = 0;
            }
            Vec::new()
        }
        "G" => {
            if let Some(pop) = app.popup.as_mut() {
                pop.scroll = scroll_max;
            }
            Vec::new()
        }
        "Enter" => {
            // On a Decision Summary `Enter` walks the answer flow:
            // the picked row chooses (the confirm line shows), the
            // confirm line sends through `korapy answer`, the boxes
            // send their text. The risky confirm screen never sends:
            // only `Esc` steps back there. Off
            // the Summary tab a Decision keeps its read-only shape.
            if on_decision_summary(app) {
                let mode = app.popup.as_ref().map(|pop| pop.answer_mode.clone());
                match mode {
                    Some(popup::AnswerMode::Pick) => {
                        // While a post is in flight choosing a row
                        // would arm a second answer the send swallows
                        // as a duplicate, so `Enter` stays quiet too.
                        if answer_sending_for_popup(app) {
                            return Vec::new();
                        }
                        let rows = popup_answer_rows(app);
                        let index = app.popup.as_ref().map(|pop| pop.option_idx).unwrap_or(0);
                        match rows.get(index).copied() {
                            Some(popup::AnswerRow::Option { number }) => {
                                let labels = popup_decision_labels(app);
                                if popup::is_risky(&labels) {
                                    if let Some(pop) = app.popup.as_mut() {
                                        pop.answer_mode = popup::AnswerMode::ConfirmRisky {
                                            labels: popup::risky_labels(&labels),
                                            option: Some(number),
                                            message: None,
                                            discuss: false,
                                        };
                                    }
                                } else if let Some(pop) = app.popup.as_mut() {
                                    pop.answer_mode =
                                        popup::AnswerMode::Confirm { number, note: None };
                                }
                            }
                            Some(popup::AnswerRow::Discuss) => {
                                return open_answer_box(app, popup::EditTarget::Discuss);
                            }
                            Some(popup::AnswerRow::Own) => {
                                return open_answer_box(app, popup::EditTarget::Own);
                            }
                            None => {}
                        }
                        return Vec::new();
                    }
                    Some(popup::AnswerMode::Confirm { number, note }) => {
                        // One send at a time: an `Enter` while the
                        // run is out is the same send, not a second.
                        if app.answer_inflight.is_some() {
                            return Vec::new();
                        }
                        return answer_send(app, Some(number), note, false);
                    }
                    Some(popup::AnswerMode::ConfirmTyped { discuss }) => {
                        if app.answer_inflight.is_some() {
                            return Vec::new();
                        }
                        let text = app
                            .popup
                            .as_ref()
                            .map(|pop| pop.answer_text.clone())
                            .unwrap_or_default();
                        return answer_send(app, None, Some(text), discuss);
                    }
                    Some(popup::AnswerMode::ConfirmRisky { .. }) => {
                        // The dashboard never sends `--confirm` on its
                        // own: `Enter` here sends nothing. `Esc` steps
                        // back.
                        return Vec::new();
                    }
                    Some(popup::AnswerMode::Edit { .. }) => {
                        // The box router owns `Enter` while a box
                        // edits; reaching here means the box closed
                        // under the keypress.
                        return Vec::new();
                    }
                    None => {}
                }
            }
            let kind = app.popup.as_ref().map(|p| p.kind);
            match kind {
                Some(popup::PopupKind::Decision) => {
                    // Off the Summary tab a Decision keeps its
                    // read-only shape: nothing sends from here.
                    Vec::new()
                }
                Some(popup::PopupKind::Agent) => {
                    // `Enter` opens the full agent view for the popup
                    // agent and closes the popup behind it.
                    if let Some(id) = app.popup.as_ref().and_then(|p| p.agent_id.clone()) {
                        app.selected = Some(id);
                        app.screen = Screen::Agent;
                        app.peek.open_before_agent = app.peek.open;
                        app.peek.open = true;
                        app.popup = None;
                    }
                    Vec::new()
                }
                _ => Vec::new(),
            }
        }
        _ => Vec::new(),
    }
}

fn update_key(app: &mut App, key: &str) -> Vec<Effect> {
    // While the `:` line or `/` search edits, keystrokes go to the
    // buffer, never through the key table (a `q` being typed must
    // not quit).
    if app.command.editing {
        return update_command_key(app, key);
    }
    if app.search.editing {
        return update_search_key(app, key);
    }
    // The Enter popup is modal: keys never reach Home behind it.
    // Digits pick options (`1`–`9`), `d`/`o` open the answer boxes,
    // so the popup takes no counts: every key goes straight to the
    // popup handler.
    if app.popup.is_some() {
        app.keys.count = None;
        app.keys.prefix = None;
        return update_popup_key(app, key);
    }
    // Any key clears a shown go-to notice and the copy-status flash: the
    // feedback reads until the operator acts again.
    app.command.notice = None;
    app.yank = None;
    // One table resolves every key: the agent view falls back
    // to the Home rows.
    let mode = match app.screen {
        Screen::Home => Mode::Home,
        Screen::Agents => Mode::Agents,
        Screen::Agent => Mode::Agent,
    };
    // Esc clears a pending count or prefix instead of closing.
    if key == "Esc" && (app.keys.prefix.is_some() || app.keys.count.is_some()) {
        app.keys.prefix = None;
        app.keys.count = None;
        return Vec::new();
    }
    // A pending prefix joins this key: `g` then `g` is `gg`. A miss
    // drops the prefix and resolves this key alone.
    if let Some(prefix) = app.keys.prefix.take() {
        let joined = format!("{prefix}{key}");
        if let Some(action) = lookup(mode, &joined).or_else(|| lookup(Mode::Home, &joined)) {
            return dispatch(app, Some(action));
        }
        app.keys.count = None;
    }
    // A digit extends the pending count: `5j` moves five rows. A
    // lone `0` never starts one: `0` alone carries no count, while
    // the `0` in `10` still extends the pending one.
    if key.len() == 1 && key.bytes().all(|b| b.is_ascii_digit()) {
        let digit = u32::from(key.bytes().next().unwrap_or(b'0') - b'0');
        if digit == 0 && app.keys.count.is_none() {
            return Vec::new();
        }
        let count = app.keys.count.unwrap_or(0);
        app.keys.count = Some(count.saturating_mul(10).saturating_add(digit));
        return Vec::new();
    }
    // A key starting a longer sequence waits for the next key.
    if key.chars().count() == 1
        && lookup(mode, key)
            .or_else(|| lookup(Mode::Home, key))
            .is_none()
        && is_sequence_prefix(mode, key)
    {
        app.keys.prefix = key.chars().next();
        return Vec::new();
    }
    dispatch(app, lookup(mode, key).or_else(|| lookup(Mode::Home, key)))
}

/// The laid-out peek body rows at the mirrored size: what the draw
/// path windows, so scroll keys clamp into the same rows the screen
/// shows. A hidden or empty peek reads zero.
fn peek_body_len(app: &App) -> usize {
    crate::peek::body_for(
        &app.peek,
        app.snapshot.as_ref(),
        app.home.view_width.max(1),
        app.ascii,
    )
    .len()
}

/// One Home frame build for peek keys: the laid-out body rows at the
/// box inner width, the frame's own visible body rows, and the drawn
/// first row for the current offset. Scroll keys clamp into these
/// same rows the draw path paints, and the drawn anchor re-sticks to
/// the same drawn row, so the keys, the anchor and the frame can
/// never disagree about the body height or the row on screen. A
/// hidden peek reads zero rows.
struct HomePeekNumbers {
    /// Laid-out body rows the frame windows (title excluded).
    body_len: usize,
    /// Body rows the pane shows (title excluded).
    visible: usize,
    /// Box inner width the rows lay out at.
    width: usize,
    /// Newest entry's head row, for the one-row pin.
    head: Option<usize>,
    /// The laid-out body rows themselves, for the post-motion window.
    rows: Vec<Vec<crate::table::CellSeg>>,
}

fn home_peek_numbers(app: &App) -> HomePeekNumbers {
    let width = app.home.view_width.min(u16::MAX as usize) as u16;
    let height = app.home.view_height.min(u16::MAX as usize) as u16;
    // The scroll math windows the same inner-width rows the draw
    // path paints, so the offset clamps into the rows it shows. The
    // rows lay out whether the pane is open or not (like the laid-out
    // length they replace): a closed pane keeps the offset inside
    // the document until the pane draws.
    let peek_width = (width as usize).saturating_sub(crate::home::PEEK_BOX_CHROME);
    let peek = peek::render_full_rows(&app.peek, app.snapshot.as_ref(), peek_width, app.ascii);
    let peek_head = peek::newest_head(&app.peek, app.snapshot.as_ref(), peek_width, app.ascii);
    let coloured = app.coloured();
    let visible = crate::home::home_frame_with_scroll(
        &app.home,
        app.snapshot.as_ref(),
        app.selected.as_deref(),
        app.footer_age().unwrap_or(0),
        crate::render::Outage::of(&app.footer, crate::render::cold_info(app)),
        width,
        height,
        app.ascii,
        &peek,
        peek_head,
        app.peek.scroll,
        app.peek.following,
        &app.search.query,
        coloured,
    )
    .peek_visible;
    let rows = if peek.is_empty() {
        Vec::new()
    } else {
        peek[1..].to_vec()
    };
    HomePeekNumbers {
        body_len: rows.len(),
        visible,
        width: peek_width,
        head: peek_head,
        rows,
    }
}

/// Re-stick the drawn anchor after a Home peek scroll motion: the
/// entry under the row the frame actually shows first for the new
/// offset, windowed through the same rows the motion clamped into.
/// The refresh then anchors the entry on screen instead of the raw
/// offset, whatever the window adjustments did to it.
fn restick_drawn(app: &mut App, numbers: &HomePeekNumbers) {
    let window = peek::AnchorWindow {
        rows: &numbers.rows,
        head: numbers.head,
        scroll: app.peek.scroll,
        visible: numbers.visible,
    };
    app.peek.drawn = app.peek.doc.as_ref().and_then(|doc| {
        peek::anchor_after_scroll(
            doc,
            numbers.width,
            app.ascii,
            app.peek.fresh,
            &window,
            app.peek.following,
        )
    });
}

/// The peek body rows the current surface shows (title excluded):
/// the agent view's rows under its header, else the Home frame's own
/// number. Scroll keys never change the layout, so the pre-mutation
/// frame reads exactly what the draw path paints; a hidden peek
/// reads zero and the clamp keeps the offset inside the document
/// until the pane draws.
fn peek_visible_body(app: &App) -> usize {
    if app.screen == Screen::Agent {
        return crate::render::agent_peek_visible(app, app.home.view_height.max(1));
    }
    home_peek_numbers(app).visible
}

/// The peek pane's current rows for the Home focus probe: the same
/// rows the frame lays out, so Tab skips exactly the panes the screen
/// hides. Laid-out row counts depend on the width (wrapping and
/// rules count), so the probe reads the mirrored size and the stored
/// glyph set, like the frame does.
fn peek_probe_lines(app: &App) -> Vec<Vec<crate::table::CellSeg>> {
    if !app.peek.open {
        return Vec::new();
    }
    peek::render_full_rows(
        &app.peek,
        app.snapshot.as_ref(),
        app.home.view_width.max(1),
        app.ascii,
    )
}

/// Run one resolved action on the Agents screen: the table owns its
/// motions (in sort order, never snapshot order), its sort cycle and
/// reverse, its peek toggle and its yank of the ticket reference;
/// search, refetch and help ride the shared arms. Pane focus stays
/// out: the table is the one focus, so focus and jump keys stay
/// quiet here.
fn dispatch_agents(app: &mut App, action: Option<Action>, count: Option<u32>) -> Vec<Effect> {
    let step_by = |app: &mut App, delta: isize| {
        agents_view::step(
            &mut app.selected,
            app.snapshot.as_ref(),
            app.agents.sort,
            app.agents.reverse,
            app.home.fold_ended,
            delta,
        )
    };
    match action {
        Some(Action::BackOrQuit) => {
            if app.home.show_help {
                app.home.show_help = false;
            } else {
                app.screen = Screen::Home;
            }
            Vec::new()
        }
        Some(Action::QuitNow) => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        Some(Action::Close) => {
            if app.home.show_help {
                app.home.show_help = false;
            } else {
                app.screen = Screen::Home;
            }
            Vec::new()
        }
        Some(Action::Open) => open_for_agent_row(app, false),
        Some(Action::OpenLog) => open_for_agent_row(app, true),
        Some(Action::Yank) => {
            // `y` copies the selected row's ticket URL: the dashboard
            // address for the row's ticket under the polled server
            // address. The effect runs the clipboard routes; the loop
            // folds the outcome back as `CopyDone`, which sets the
            // prompt-row flash, so the line always names what
            // happened. A ticketless row yanks nothing: the prompt
            // row flashes that instead of copying an invented URL.
            let url = app.selected.as_deref().and_then(|id| {
                crate::home::agent_link_for(app.snapshot.as_ref(), id, &app.server_addr)
            });
            match url {
                Some(url) => vec![Effect::Yank(url)],
                None => {
                    app.yank = Some(YankFlash {
                        line: words::NOTHING_TO_YANK.to_string(),
                        ticks_left: YANK_TICKS,
                    });
                    Vec::new()
                }
            }
        }
        Some(Action::YankRef) => {
            // `Y` copies the selected row's ticket reference: the
            // short word the `TICKET` column shows, for pasting into
            // a chat. A ticketless row yanks nothing, like `y`.
            let reference = app.selected.as_deref().and_then(|id| {
                peek::row_for_id(app.snapshot.as_ref(), id).and_then(|row| {
                    let reference = crate::home::ticket_ref(row);
                    (reference != words::NO_TICKET).then(|| crate::render::clean(&reference))
                })
            });
            match reference {
                Some(reference) => vec![Effect::Yank(reference)],
                None => {
                    app.yank = Some(YankFlash {
                        line: words::NOTHING_TO_YANK.to_string(),
                        ticks_left: YANK_TICKS,
                    });
                    Vec::new()
                }
            }
        }
        Some(Action::PeekFollow) => {
            // `p` opens the peek below the table and pins follow to
            // the selection (closing it when open again), so the pin
            // draws where the peek shows. The worker fetches only
            // while the pane is open, so a closed pane costs zero
            // calls, exactly like Home.
            app.peek.open = !app.peek.open;
            let current = match (&app.snapshot, &app.selected) {
                (Some(snapshot), Some(selected)) => peek::parse_selected(snapshot, selected),
                _ => None,
            };
            let body_len = peek_body_len(app);
            peek::on_action(
                &mut app.peek,
                Action::PeekFollow,
                current.as_ref(),
                body_len,
                0,
            )
        }
        Some(Action::OpenAgents) => Vec::new(),
        Some(Action::CycleSort) => {
            app.agents.sort = app.agents.sort.next();
            agents_view::ensure_selection(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
            );
            Vec::new()
        }
        Some(Action::ReverseSort) => {
            // `S` inverts whichever sort shows: ties keep snapshot
            // order, since the reverse flips the comparison, never
            // the stability. The bottom border names the direction.
            app.agents.reverse = !app.agents.reverse;
            agents_view::ensure_selection(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
            );
            Vec::new()
        }
        Some(Action::FoldEnded) => {
            app.home.fold_ended = !app.home.fold_ended;
            agents_view::ensure_selection(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
            );
            Vec::new()
        }
        Some(Action::Refetch) => {
            app.arm_retry();
            let mut effects = vec![Effect::FetchSnapshot];
            if let Some(target) = peek::ask_for(app) {
                effects.push(Effect::FetchPeek {
                    id: target.id,
                    repo: target.repo,
                    number: target.number,
                    role: target.role,
                });
            }
            effects
        }
        Some(Action::Search) => {
            if app.home.show_help {
                app.home.show_help = false;
                return Vec::new();
            }
            app.search.editing = true;
            app.search.query.clear();
            app.search.current = 0;
            app.search.saved = search::SavedCursor {
                need_cursor: app.home.need_cursor,
                selected: app.selected.clone(),
                focus: app.home.focus,
            };
            Vec::new()
        }
        Some(Action::NextMatch) => step_match(app, true),
        Some(Action::PrevMatch) => step_match(app, false),
        Some(Action::CommandLine) => {
            if app.home.show_help {
                app.home.show_help = false;
                return Vec::new();
            }
            app.command.editing = true;
            app.command.buffer.clear();
            app.command.notice = None;
            Vec::new()
        }
        Some(Action::Help) => {
            app.home.show_help = !app.home.show_help;
            if app.home.show_help {
                app.home.help_scroll = 0;
            }
            Vec::new()
        }
        Some(Action::MoveUp) => {
            step_by(app, -count.map(|n| n as isize).unwrap_or(1));
            Vec::new()
        }
        Some(Action::MoveDown) => {
            step_by(app, count.map(|n| n as isize).unwrap_or(1));
            Vec::new()
        }
        Some(Action::MoveCount(n)) => {
            step_by(app, n as isize);
            Vec::new()
        }
        Some(Action::FirstRow) => {
            agents_view::edge(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
                false,
            );
            Vec::new()
        }
        Some(Action::LastRow) => {
            peek::refollow(&mut app.peek);
            agents_view::edge(
                &mut app.selected,
                app.snapshot.as_ref(),
                app.agents.sort,
                app.agents.reverse,
                app.home.fold_ended,
                true,
            );
            Vec::new()
        }
        Some(Action::HalfDown) => {
            let half = (app.home.view_height / 2).max(1) as isize;
            step_by(app, half);
            Vec::new()
        }
        Some(Action::HalfUp) => {
            let half = (app.home.view_height / 2).max(1) as isize;
            step_by(app, -half);
            Vec::new()
        }
        // Pane focus and jumps stay quiet: the table is the one
        // focus, so `Tab`, `h`/`l` and the `g` jumps park nowhere.
        _ => Vec::new(),
    }
}

/// Run one resolved action: app-level transitions stay here, and
/// each pane group dispatches to its slot's stub handler so T2, T3
/// and later tickets never edit the same match arm.
fn dispatch(app: &mut App, action: Option<Action>) -> Vec<Effect> {
    // The pending count spends on exactly one dispatched action and
    // only the step motions honor it (section 3 allows counts on
    // `j`/`k` only): a count before any other action evaporates
    // instead of parking across unrelated keys.
    let count = app.keys.count.take();
    // T3: `G` re-pins peek to the selection wherever focus sits
    // (`paused, G to follow`): idempotent, and the worker fetches
    // only when the resolved target actually changed.
    if action == Some(Action::LastRow) {
        peek::refollow(&mut app.peek);
        // `G` reaches the tail from any focus: park the request so
        // a retarget fetch landing after it still reaches the new
        // tail, and move the shown pane at once. The peek-focus arm
        // below re-applies the same tail, idempotently.
        if app.screen == Screen::Agent {
            let visible = peek_visible_body(app);
            let body_len = peek_body_len(app);
            peek::goto_tail(&mut app.peek, body_len, visible);
        } else {
            // One frame build feeds the clamp and the anchor
            // together, so the tail the keys park on and the entry
            // the refresh anchors can never disagree.
            let numbers = home_peek_numbers(app);
            peek::goto_tail(&mut app.peek, numbers.body_len, numbers.visible);
            restick_drawn(app, &numbers);
        }
    }
    // T3: movement keys scroll the peek pane while it holds focus
    // (design 1.1, key map section 3). A count rides along with its
    // direction intact, so `5k` climbs where `5j` descends; the Home
    // motion arm below keeps its own count handoff untouched. The
    // offset clamps into the visible window at once (the same
    // number the draw path windows), so `G` parks exactly on the
    // end and one `k` moves one line.
    if app.home.focus == Pane::Peek && action.is_some_and(peek::is_scroll_action) {
        if app.screen == Screen::Agent {
            let visible = peek_visible_body(app);
            let body_len = peek_body_len(app);
            match (action.unwrap(), count) {
                (Action::MoveUp, Some(n)) => {
                    // A counted climb (`5k`) pauses like a plain `k`:
                    // the reader is leaving the live tail.
                    peek::pause_for_up_scroll(&mut app.peek);
                    peek::scroll_by(&mut app.peek, -(n as i64), body_len, visible);
                    return Vec::new();
                }
                (Action::MoveDown, Some(n)) => {
                    peek::scroll_by(&mut app.peek, n as i64, body_len, visible);
                    return Vec::new();
                }
                // Scroll motions never retarget: no re-follow comparison.
                (other, _) => {
                    return peek::on_action(&mut app.peek, other, None, body_len, visible);
                }
            }
        }
        // One frame build feeds the clamp and the anchor together,
        // so the row the keys move to and the entry the refresh
        // anchors can never disagree.
        let numbers = home_peek_numbers(app);
        match (action.unwrap(), count) {
            (Action::MoveUp, Some(n)) => {
                // A counted climb (`5k`) pauses like a plain `k`: the
                // reader is leaving the live tail.
                peek::pause_for_up_scroll(&mut app.peek);
                peek::scroll_by(
                    &mut app.peek,
                    -(n as i64),
                    numbers.body_len,
                    numbers.visible,
                );
                restick_drawn(app, &numbers);
                return Vec::new();
            }
            (Action::MoveDown, Some(n)) => {
                peek::scroll_by(&mut app.peek, n as i64, numbers.body_len, numbers.visible);
                restick_drawn(app, &numbers);
                return Vec::new();
            }
            // Scroll motions never retarget: no re-follow comparison.
            // A re-pin keeps the reader's place and its anchor; every
            // motion that moves the offset re-sticks the anchor to
            // the row the frame actually shows.
            (other, _) => {
                let out = peek::on_action(
                    &mut app.peek,
                    other,
                    None,
                    numbers.body_len,
                    numbers.visible,
                );
                if !matches!(other, Action::PeekFollow) {
                    restick_drawn(app, &numbers);
                }
                return out;
            }
        }
    }
    // The Home focus probe sizes these lines; rendering them once per
    // dispatch keeps Tab, Enter and `gp` on the rows the screen shows.
    let peek = peek_probe_lines(app);
    // The Agents screen owns its motions and its sort: pane focus
    // and Home snapshot order stay out of the table.
    if app.screen == Screen::Agents {
        return dispatch_agents(app, action, count);
    }
    match action {
        Some(Action::BackOrQuit) => {
            // The help overlay backs out first: `?` then `q` closes
            // the overlay and stays, like Esc. Only with no overlay
            // open does `q` quit on Home or back out elsewhere.
            if app.home.show_help {
                app.home.show_help = false;
                Vec::new()
            } else if app.screen == Screen::Home {
                app.quit = true;
                vec![Effect::Quit(0)]
            } else if app.screen == Screen::Agent {
                app.screen = app.agent_return;
                app.peek.open = app.peek.open_before_agent;
                Vec::new()
            } else {
                app.screen = Screen::Home;
                Vec::new()
            }
        }
        Some(Action::QuitNow) => {
            app.quit = true;
            vec![Effect::Quit(0)]
        }
        Some(Action::Close) => {
            // Esc closes the help overlay first and never quits;
            // with no overlay open the Limits overlay goes next
            // (staying on the Limits pane), then the agent view
            // (restoring the pane's prior openness), and on the peek
            // pane focus returns to the list (the spec: Esc back to
            // the list). The pane stays open on Home.
            if app.home.show_help {
                app.home.show_help = false;
            } else if app.screen == Screen::Home && app.home.limits_overlay {
                // The Limits overlay is one state bit with one
                // resolver: route Esc through the Home slot, which
                // dismisses the overlay in place.
                let coloured = app.coloured();
                home::on_action(
                    &mut app.home,
                    &mut app.selected,
                    app.snapshot.as_ref(),
                    Action::Close,
                    &peek,
                    coloured,
                );
            } else if app.screen == Screen::Agent {
                app.screen = app.agent_return;
                app.peek.open = app.peek.open_before_agent;
            } else if app.home.focus == crate::layout::Pane::Peek {
                app.home.focus = crate::layout::Pane::Agents;
            }
            Vec::new()
        }
        Some(Action::Open) => open_for_enter(app, &peek, false),
        Some(Action::OpenLog) => open_for_enter(app, &peek, true),
        Some(Action::OpenAgents) => {
            // `a` opens the Agents table from Home: peek focus
            // returns to the list first (a peek scroll must never
            // swallow the table's motions), and the selection
            // reclamps to the table's sort order.
            if app.screen == Screen::Home {
                if app.home.focus == crate::layout::Pane::Peek {
                    app.home.focus = crate::layout::Pane::Agents;
                }
                agents_view::ensure_selection(
                    &mut app.selected,
                    app.snapshot.as_ref(),
                    app.agents.sort,
                    app.agents.reverse,
                    app.home.fold_ended,
                );
                app.screen = Screen::Agents;
            }
            Vec::new()
        }
        Some(Action::CycleSort) => Vec::new(),
        Some(Action::ReverseSort) => Vec::new(),
        Some(Action::Yank) => {
            // `y` copies the shown ticket URL: the server-sent ticket
            // URL when one reads, else the cursor item's route on
            // Needs you under the polled server address; on an agent
            // row (the Home Running-now focus, or the full-screen
            // agent view) the row's ticket route under the polled
            // address. The effect runs the clipboard routes; the loop
            // folds the outcome back as `CopyDone`, which sets the
            // prompt-row flash, so the line always names what
            // happened. Anywhere else `y` stays quiet, and an item
            // with no URL flashes that instead of copying nothing.
            let detail =
                if app.screen == Screen::Home && app.home.focus == crate::layout::Pane::NeedsYou {
                    home::need_detail_for(app.snapshot.as_ref(), app.home.need_cursor)
                } else {
                    None
                };
            match detail {
                Some(detail) => {
                    match home::need_link_for(app.snapshot.as_ref(), &detail, &app.server_addr) {
                        Some(url) => vec![Effect::Yank(url)],
                        None => {
                            app.yank = Some(YankFlash {
                                line: words::NOTHING_TO_YANK.to_string(),
                                ticks_left: YANK_TICKS,
                            });
                            Vec::new()
                        }
                    }
                }
                None => {
                    // The agent fallback reads only where an agent
                    // row shows: the Agents screen, the agent view,
                    // and the Home Running-now focus. Anywhere else
                    // `y` stays quiet even with a kept selection.
                    let url = (app.screen == Screen::Agents
                        || app.screen == Screen::Agent
                        || app.screen == Screen::Home
                            && app.home.focus == crate::layout::Pane::Agents)
                        .then(|| {
                            app.selected.as_deref().and_then(|id| {
                                home::agent_link_for(app.snapshot.as_ref(), id, &app.server_addr)
                            })
                        })
                        .flatten();
                    match url {
                        Some(url) => vec![Effect::Yank(url)],
                        None => {
                            if app.screen == Screen::Home
                                && app.home.focus == crate::layout::Pane::Agents
                                || app.screen == Screen::Agent
                            {
                                app.yank = Some(YankFlash {
                                    line: words::NOTHING_TO_YANK.to_string(),
                                    ticks_left: YANK_TICKS,
                                });
                            }
                            Vec::new()
                        }
                    }
                }
            }
        }
        Some(Action::YankRef) => {
            // `Y` copies the shown ticket reference (`repo#number`):
            // the needs-you cursor's ref, else the selected agent
            // row's. A missing ref flashes like a missing URL;
            // anywhere else `Y` stays quiet.
            let reference = if app.screen == Screen::Home
                && app.home.focus == crate::layout::Pane::NeedsYou
            {
                home::need_detail_for(app.snapshot.as_ref(), app.home.need_cursor).and_then(
                    |detail| {
                        let reference = crate::render::clean(&detail.ref_);
                        (!reference.is_empty()).then_some(reference)
                    },
                )
            } else if app.screen == Screen::Agents
                || app.screen == Screen::Agent
                || app.screen == Screen::Home && app.home.focus == crate::layout::Pane::Agents
            {
                // The agent fallback reads only where an agent row
                // shows, like `y`: anywhere else `Y` stays quiet
                // even with a kept selection.
                app.selected.as_deref().and_then(|id| {
                    peek::row_for_id(app.snapshot.as_ref(), id).and_then(|row| {
                        let reference = home::ticket_ref(row);
                        (reference != words::NO_TICKET).then(|| crate::render::clean(&reference))
                    })
                })
            } else {
                None
            };
            match reference {
                Some(reference) => vec![Effect::Yank(reference)],
                None => {
                    if app.screen == Screen::Agent
                        || app.screen == Screen::Home
                            && !matches!(
                                app.home.focus,
                                crate::layout::Pane::Peek | crate::layout::Pane::Limits
                            )
                    {
                        app.yank = Some(YankFlash {
                            line: words::NOTHING_TO_YANK.to_string(),
                            ticks_left: YANK_TICKS,
                        });
                    }
                    Vec::new()
                }
            }
        }
        Some(Action::Refetch) => {
            // T3: an explicit refresh refetches the peek pane too,
            // but only while the pane is on screen: the worker
            // drains the refresh slot unconditionally, so parking a
            // hidden target would cost a call the ticket forbids. A
            // hidden pane costs zero peek calls, even on `r`.
            // The forced poll restamps the worker's timer from now,
            // so the countdown re-arms to the full wait with it: `r`
            // still retries at once, and the number stays true after.
            app.arm_retry();
            let mut effects = vec![Effect::FetchSnapshot];
            if let Some(target) = peek::ask_for(app) {
                effects.push(Effect::FetchPeek {
                    id: target.id,
                    repo: target.repo,
                    number: target.number,
                    role: target.role,
                });
            }
            effects
        }
        Some(Action::PeekFollow) => {
            // `p` toggles the pane: opening moves focus to it and
            // pins follow to the selection (an unchanged target
            // keeps the reader's place); closing returns focus to
            // Running now. On the agent view the pane is the view,
            // so `p` stays quiet there.
            if app.screen != Screen::Home {
                return Vec::new();
            }
            if app.peek.open {
                app.peek.open = false;
                app.home.focus = crate::layout::Pane::Agents;
                Vec::new()
            } else {
                app.peek.open = true;
                if crate::home::peek_focus_draws(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    &peek_probe_lines(app),
                    app.coloured(),
                ) {
                    app.home.focus = crate::layout::Pane::Peek;
                }
                let current = match (&app.snapshot, &app.selected) {
                    (Some(snapshot), Some(selected)) => peek::parse_selected(snapshot, selected),
                    _ => None,
                };
                let body_len = peek_body_len(app);
                peek::on_action(
                    &mut app.peek,
                    Action::PeekFollow,
                    current.as_ref(),
                    body_len,
                    0,
                )
            }
        }
        Some(Action::JumpPeek) => {
            // `gp` sets focus to Peek while the pane draws and
            // stays quiet otherwise, so focus never parks where no
            // pane shows.
            if app.screen == Screen::Home
                && crate::home::peek_focus_draws(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    &peek_probe_lines(app),
                    app.coloured(),
                )
            {
                app.home.focus = crate::layout::Pane::Peek;
            }
            Vec::new()
        }
        // T5 owns `/` search and the `:` command line: `/` starts
        // editing, `n` / `N` step the matches, `:` opens the line.
        // Either key closes the help overlay first instead of
        // opening under it. Unmapped keys stay quiet.
        Some(Action::Search) => {
            if app.home.show_help {
                app.home.show_help = false;
                return Vec::new();
            }
            app.search.editing = true;
            app.search.query.clear();
            app.search.current = 0;
            app.search.saved = search::SavedCursor {
                need_cursor: app.home.need_cursor,
                selected: app.selected.clone(),
                focus: app.home.focus,
            };
            Vec::new()
        }
        Some(Action::NextMatch) => step_match(app, true),
        Some(Action::PrevMatch) => step_match(app, false),
        Some(Action::CommandLine) => {
            if app.home.show_help {
                app.home.show_help = false;
                return Vec::new();
            }
            app.command.editing = true;
            app.command.buffer.clear();
            app.command.notice = None;
            Vec::new()
        }
        None => Vec::new(),
        Some(
            scroll @ (Action::MoveUp
            | Action::MoveDown
            | Action::MoveCount(_)
            | Action::FirstRow
            | Action::LastRow
            | Action::HalfDown
            | Action::HalfUp),
        ) if app.home.show_help => {
            // The boxed help scrolls its key rows under the pinned
            // legend tail while open, so the Home cursor never moves
            // behind the overlay. `G` parks at the last row; the draw
            // clamps every offset into the visible window.
            let count = count.map(|n| n as usize).unwrap_or(1).max(1);
            if matches!(scroll, Action::FirstRow) {
                app.home.help_scroll = 0;
            } else if matches!(scroll, Action::LastRow) {
                app.home.help_scroll = usize::MAX / 2;
            } else {
                let delta = match scroll {
                    Action::MoveUp => -(count as isize),
                    Action::MoveDown => count as isize,
                    Action::MoveCount(n) => n as isize,
                    Action::HalfDown => (10 * count) as isize,
                    Action::HalfUp => -((10 * count) as isize),
                    _ => 0,
                };
                app.home.help_scroll = app.home.help_scroll.saturating_add_signed(delta);
            }
            Vec::new()
        }
        Some(home_action @ (Action::MoveUp | Action::MoveDown)) => {
            // A count rides along into the motion with its direction:
            // `5j` reaches the Home slot as down five, `5k` as up
            // five. Any other action spends the pending count by
            // resolving alone.
            let home_action = match (home_action, count) {
                (Action::MoveUp, Some(n)) => Action::MoveCount(-(n.min(i32::MAX as u32) as i32)),
                (Action::MoveDown, Some(n)) => Action::MoveCount(n.min(i32::MAX as u32) as i32),
                (action, _) => action,
            };
            let coloured = app.coloured();
            home::on_action(
                &mut app.home,
                &mut app.selected,
                app.snapshot.as_ref(),
                home_action,
                &peek,
                coloured,
            )
        }
        Some(home_action) => {
            let coloured = app.coloured();
            home::on_action(
                &mut app.home,
                &mut app.selected,
                app.snapshot.as_ref(),
                home_action,
                &peek,
                coloured,
            )
        }
    }
}

impl App {
    /// Whether colour-gated marks may read: true at every depth but
    /// `NO_COLOR`, derived from the stored palette wherever a frame
    /// assembles, so no frame state stores the fact twice.
    pub fn coloured(&self) -> bool {
        self.palette.depth != theme::ColorDepth::None
    }

    /// The go-to candidate rows for the `:` line while it edits:
    /// the first `GOTO_CANDIDATES_MAX` matches in jump order, or
    /// the one no-match line when the query matches nothing. Empty
    /// unless a go-to query edits.
    pub fn command_candidate_rows(&self) -> Vec<String> {
        if !self.command.editing {
            return Vec::new();
        }
        let query = self.command.buffer.trim();
        if query.is_empty() {
            return Vec::new();
        }
        if !matches!(search::parse_command(query), search::Command::GoTo(_)) {
            return Vec::new();
        }
        let candidates =
            search::goto_candidates(self.snapshot.as_ref(), query, self.home.fold_ended);
        if candidates.is_empty() {
            return vec![words::no_command_match_line(query)];
        }
        candidates
            .into_iter()
            .take(search::GOTO_CANDIDATES_MAX)
            .map(|(id, reference)| {
                // Server text reaches the buffer through `put`,
                // which truncates but never cleans: strip control
                // bytes here so an id can never move the cursor.
                words::goto_candidate_line(
                    &crate::render::clean(&reference),
                    &crate::render::clean(&id),
                )
            })
            .collect()
    }

    /// The search/command prompt line, when one is open, a query is
    /// active, a notice reads, or a copy-status flash reads:
    /// `:buffer` while the command line edits, `/query` while
    /// search edits, `/query (i/N)` once a query is kept for `n` /
    /// `N`, the feedback line after a go-to with no match, and the
    /// copy outcome for ten ticks after `y`. `None` keeps the
    /// screen exactly as before T5.
    /// Every word comes from the words module; the position clamps a
    /// kept index a refetch shrank under, so the prompt never reads
    /// past the list.
    pub fn prompt_line(&self) -> Option<String> {
        if self.command.editing {
            return Some(words::command_line(&self.command.buffer));
        }
        if let Some(notice) = &self.command.notice {
            return Some(notice.clone());
        }
        // The yank flash rides the prompt row above the hint bar, so
        // the copied URL stays visible where the terminal refuses
        // the OSC 52 sequence.
        if let Some(flash) = &self.yank {
            return Some(flash.line.clone());
        }
        if self.search.editing {
            return Some(words::search_line(&self.search.query));
        }
        if self.search.query.is_empty() {
            return None;
        }
        let hits = screen_hits(self);
        if hits.is_empty() {
            return Some(words::search_no_match_line(&self.search.query));
        }
        let current = self.search.current.min(hits.len() - 1);
        Some(words::search_kept_line(
            &self.search.query,
            current,
            hits.len(),
        ))
    }

    /// The as-of age the footer carries, when it carries one.
    pub fn footer_age(&self) -> Option<u64> {
        match &self.footer {
            Some(Footer::Ok { age_s, .. })
            | Some(Footer::Down { age_s, .. })
            | Some(Footer::Slow { age_s, .. })
            | Some(Footer::DirectError { age_s, .. })
            | Some(Footer::BadSnapshot { age_s, .. })
            | Some(Footer::SchemaWarning { age_s, .. }) => Some(*age_s),
            _ => None,
        }
    }

    /// The worker's current wait for this miss streak, mirrored
    /// for the header: one interval while healthy, the shared
    /// backoff step per miss after that. A streak with no live
    /// snapshot yet counts the startup direct poll, which never
    /// stepped the worker schedule, so it reads one step back: the
    /// first failed poll names one interval, the second two,
    /// matching the worker's walk exactly.
    fn scheduled_retry_s(&self) -> u64 {
        if self.missed == 0 {
            return self.poll_s;
        }
        let stepped = self
            .missed
            .saturating_sub(u32::from(self.snapshot.is_none()));
        retry_interval_s(self.poll_s, stepped)
    }

    /// Re-arm the retry countdown from the scheduler's current
    /// wait, so the header counts to the same retry the worker
    /// waits for.
    fn arm_retry(&mut self) {
        self.retry_in_s = self.scheduled_retry_s().max(1);
    }

    /// Seconds since the snapshot's own `now`: the pure age for one
    /// tick, falling back to the carried age before the first read.
    fn as_of_age(&self, now_epoch_s: u64) -> u64 {
        self.snapshot
            .as_ref()
            .and_then(|doc| doc.fleet_header.as_ref())
            .and_then(|header| header.now)
            .map(|now| now_epoch_s.saturating_sub(now as u64))
            .unwrap_or_else(|| self.footer_age().unwrap_or(0))
    }

    /// The selected agent id, for the peek request's ticket and role.
    /// T3 owns ticket+role parsing: the row's ticket repo and number
    /// plus its role, so a worker and a reviewer on one ticket
    /// address different peeks. Nothing addressed costs zero calls.
    pub fn selected_parts(&self) -> Option<(String, u64, Option<String>)> {
        let target =
            peek::resolve_target(self.snapshot.as_ref(), self.selected.as_deref(), &self.peek)?;
        Some((target.repo, target.number, target.role))
    }

    /// Fold a version answer into the footer. Pure: the caller
    /// performs the IO and hands the answer over. A match changes
    /// nothing; a mismatch sets the warning or refusal footer.
    pub fn note_version(&mut self, doc: &VersionDoc) {
        self.last_schema = Some(doc.schema_version);
        match check_version(doc) {
            VersionCheck::Current => {}
            VersionCheck::ApiMismatch { server_api } => {
                self.footer = Some(Footer::ApiMismatch {
                    line: words::api_mismatch_line(BUILT_API_VERSION, server_api),
                });
            }
            VersionCheck::SchemaNewer { server_schema } => {
                let age_s = self.footer_age().unwrap_or(0);
                self.footer = Some(Footer::SchemaWarning {
                    line: words::schema_newer_line(BUILT_SCHEMA_VERSION, server_schema),
                    age_s,
                });
            }
            VersionCheck::SchemaOlder { server_schema } => {
                let age_s = self.footer_age().unwrap_or(0);
                self.footer = Some(Footer::SchemaWarning {
                    line: words::schema_older_line(BUILT_SCHEMA_VERSION, server_schema),
                    age_s,
                });
            }
        }
    }

    /// Fold one fetch answer into the app state. Pure: the caller
    /// performs the IO and hands the answer over. A 401 keeps its
    /// own footer instead of the down state. A refused API major
    /// keeps its footer (only the version re-check clears it) while
    /// the directly-read fleet keeps updating beneath it, so a
    /// refusal never blocks fleet data. A fresh snapshot carrying a
    /// schema different from the last one seen emits a version
    /// re-check, and a snapshot at the warned-about schema keeps the
    /// startup warning instead of flipping back to ok. Before any
    /// version answer arrived the first snapshot compares against
    /// the built-for schema, so down-at-startup then up at a newer
    /// schema still re-checks instead of absorbing the change. A
    /// failed direct read names what failed with the last-good age
    /// (or the retry countdown before the first read) instead of
    /// presenting kept rows as current.
    /// Fold a failed poll into the footer: Slow, Down and BadSnapshot share it.
    ///
    /// `template` names the variant (Slow keeps its elapsed read);
    /// the age and the cold address fill in from the current state.
    /// A wrong token or a schema warning keeps its own sentence: a
    /// later failed poll must not flip it back. Before the first read
    /// the waiting line flips to the cold variant, carrying the tried
    /// address so the honest empty screen names it; the first success
    /// replaces the whole footer with ok, leaving no residue.
    fn note_unreachable(&mut self, template: Footer) {
        self.missed += 1;
        // The countdown mirrors the scheduler's wait for this
        // streak, so the header counts to the same retry.
        self.arm_retry();
        if self.snapshot.is_none() {
            if let Some(Footer::Waiting { addr }) = self.footer.clone() {
                let cold = match template {
                    Footer::Slow { elapsed_s, .. } => Footer::Slow {
                        age_s: 0,
                        addr: Some(addr),
                        elapsed_s,
                    },
                    Footer::BadSnapshot { detail, .. } => Footer::BadSnapshot {
                        age_s: 0,
                        addr: Some(addr),
                        detail,
                    },
                    _ => Footer::Down {
                        age_s: 0,
                        addr: Some(addr),
                    },
                };
                self.footer = Some(cold);
                return;
            }
        }
        let sticky = matches!(
            self.footer,
            Some(Footer::WrongToken) | Some(Footer::SchemaWarning { .. })
        );
        if !sticky {
            // Before the first read the tried address rides
            // along across further misses, so the empty
            // screen keeps naming it until the first success.
            let addr = match &self.footer {
                Some(Footer::Down { addr, .. })
                | Some(Footer::Slow { addr, .. })
                | Some(Footer::BadSnapshot { addr, .. })
                    if self.snapshot.is_none() =>
                {
                    addr.clone()
                }
                _ => None,
            };
            let age_s = self.footer_age().unwrap_or(0);
            let next = match template {
                Footer::Slow { elapsed_s, .. } => Footer::Slow {
                    age_s,
                    addr,
                    elapsed_s,
                },
                Footer::BadSnapshot { detail, .. } => Footer::BadSnapshot {
                    age_s,
                    addr,
                    detail,
                },
                _ => Footer::Down { age_s, addr },
            };
            self.footer = Some(next);
        }
    }

    /// Fold a failed direct read into the footer: the kept rows stay
    /// on screen but never present as current. The footer names what
    /// failed with the last-good age (or the live retry countdown
    /// before the first read), and the miss streak re-arms the header
    /// countdown like every other failed poll.
    fn note_direct_failure(&mut self, detail: String) {
        self.missed += 1;
        self.arm_retry();
        if self.snapshot.is_none() {
            self.footer = Some(Footer::DirectError { detail, age_s: 0 });
            return;
        }
        // A wrong token, a schema warning, or an API refusal keeps
        // its own sentence: a later failed poll must not flip it back.
        let sticky = matches!(
            self.footer,
            Some(Footer::WrongToken)
                | Some(Footer::SchemaWarning { .. })
                | Some(Footer::ApiMismatch { .. })
        );
        if !sticky {
            let age_s = self.footer_age().unwrap_or(0);
            self.footer = Some(Footer::DirectError { detail, age_s });
        }
    }

    pub fn note_fetch(&mut self, answer: Result<SnapshotFetch, ClientError>) -> Vec<Effect> {
        // No refusal gate: the fleet reads directly from the host,
        // so a refused API major never blocks fleet data (the
        // refusal footer stays for the API-fed panes).
        match answer {
            Ok(SnapshotFetch::Fresh {
                snapshot,
                etag,
                read_s,
            }) => {
                let changed = match self.last_schema {
                    Some(seen) => seen != snapshot.schema_version,
                    None => snapshot.schema_version != BUILT_SCHEMA_VERSION,
                };
                self.last_schema = Some(snapshot.schema_version);
                self.snapshot = Some(*snapshot);
                self.etag = etag;
                self.missed = 0;
                // The first success clears the countdown residue: the
                // next scheduled poll is one interval out, like the
                // worker's own reset.
                self.arm_retry();
                // A fresh snapshot reclamps the Home selection: an id
                // that is still visible survives, anything else falls
                // back to the first visible row, so the cursor never
                // points past the list. On the Agents screen the
                // table's sort order reclamps instead.
                home::ensure_selection(&mut self.home, &mut self.selected, self.snapshot.as_ref());
                if self.screen == Screen::Agents {
                    agents_view::ensure_selection(
                        &mut self.selected,
                        self.snapshot.as_ref(),
                        self.agents.sort,
                        self.agents.reverse,
                        self.home.fold_ended,
                    );
                }
                // A refetch can shrink the `/` hit list under a kept
                // query: reclamp the kept match index too, so the
                // prompt never reads past the list (no `(3/1)`).
                let hits = search::matches_for(
                    self.snapshot.as_ref(),
                    &self.search.query,
                    self.home.fold_ended,
                );
                self.search.current = if hits.is_empty() {
                    0
                } else {
                    self.search.current.min(hits.len() - 1)
                };
                // The header shows its own read time past 2 s, so a
                // slow read names itself even on a good poll. A
                // refusal footer sticks: the version route said
                // refused, and only its re-check clears it. The
                // directly-read fleet keeps updating beneath the
                // refusal line either way.
                let read = if read_s > 2 { Some(read_s) } else { None };
                if !matches!(self.footer, Some(Footer::ApiMismatch { .. }))
                    && (changed || !matches!(self.footer, Some(Footer::SchemaWarning { .. })))
                {
                    self.footer = Some(Footer::Ok {
                        age_s: 0,
                        read_s: read,
                    });
                }
                if changed {
                    self.note_reachability_and_gone();
                    return vec![Effect::FetchVersion];
                }
            }
            Ok(SnapshotFetch::NotModified) => {
                // A 304 proves the server answered: the miss streak
                // ends here exactly like the worker's own reset, so
                // the two counts stay in lockstep.
                self.missed = 0;
                self.arm_retry();
            }
            Err(ClientError::Unauthorized) => {
                self.missed += 1;
                self.arm_retry();
                self.footer = Some(Footer::WrongToken);
            }
            Err(ClientError::Warming) => {
                // Warming proves the server is up: a cold down state
                // flips back to waiting, the miss streak clears, and
                // the next poll stays one interval out. Data keeps its
                // footer; only the countdown restarts.
                self.missed = 0;
                self.arm_retry();
                if self.snapshot.is_none()
                    && !matches!(self.footer, Some(Footer::Waiting { .. }))
                    && !matches!(
                        self.footer,
                        Some(Footer::WrongToken) | Some(Footer::SchemaWarning { .. })
                    )
                {
                    let addr = match self.footer.clone() {
                        Some(Footer::Down { addr, .. })
                        | Some(Footer::Slow { addr, .. })
                        | Some(Footer::BadSnapshot { addr, .. }) => {
                            addr.unwrap_or_else(|| self.server_addr.clone())
                        }
                        _ => self.server_addr.clone(),
                    };
                    self.footer = Some(Footer::Waiting { addr });
                }
            }
            Err(ClientError::Slow { elapsed_s, .. }) => {
                self.note_unreachable(Footer::Slow {
                    age_s: 0,
                    addr: None,
                    elapsed_s,
                });
            }
            Err(ClientError::Direct(detail)) => {
                self.note_direct_failure(detail);
            }
            Err(ClientError::BadSnapshot(detail)) => {
                self.note_unreachable(Footer::BadSnapshot {
                    age_s: 0,
                    addr: None,
                    detail,
                });
            }
            Err(_) => {
                self.note_unreachable(Footer::Down {
                    age_s: 0,
                    addr: None,
                });
            }
        }
        self.note_reachability_and_gone();
        Vec::new()
    }
    /// Fire toasts on a reachability change and when the popup's
    /// item leaves Needs you. Called on every fold, including the
    /// schema-change early return, so a refetch that reorders the
    /// list still names the gone item under the popup.
    fn note_reachability_and_gone(&mut self) {
        // An outage stays in the title row; a toast fires only on a
        // change of reachability.
        let is_down = matches!(
            self.footer,
            Some(Footer::Down { .. })
                | Some(Footer::Slow { .. })
                | Some(Footer::DirectError { .. })
                | Some(Footer::BadSnapshot { .. })
        );
        // Before the first success the honest empty screen names the
        // outage in the title row with the retry countdown; no toast
        // fires until live data exists to keep showing.
        let slow = matches!(self.footer, Some(Footer::Slow { .. }));
        let direct = matches!(self.footer, Some(Footer::DirectError { .. }));
        let bad = matches!(self.footer, Some(Footer::BadSnapshot { .. }));
        if is_down && !self.was_down && self.snapshot.is_some() {
            // A slow server did answer TCP, so its toast names the
            // slowness instead of an outage; a failed direct read
            // names itself the same way, and a bad snapshot names
            // the bad data instead of unreachable.
            self.toast = Some(popup::Toast {
                message: if slow {
                    "server slow; retrying".to_string()
                } else if direct {
                    "snapshot read failed; retrying".to_string()
                } else if bad {
                    "bad snapshot; retrying".to_string()
                } else {
                    "server unreachable; retrying".to_string()
                },
                error: true,
                ticks_left: popup::TOAST_ERR_TICKS,
            });
        } else if !is_down && self.was_down && self.snapshot.is_some() {
            self.toast = Some(popup::Toast {
                message: "server reachable again".to_string(),
                error: false,
                ticks_left: popup::TOAST_OK_TICKS,
            });
        }
        self.was_down = is_down;
        // Home keeps updating behind the popup; if the item left
        // Needs you the popup says so and a toast fires once. It
        // never closes itself.
        if let Some(pop) = self.popup.as_mut() {
            if pop.need_id.is_some()
                && !popup::item_still_listed(
                    self.snapshot.as_ref(),
                    pop.need_cursor,
                    pop.need_id.as_ref(),
                )
                && !pop.gone_announced
            {
                pop.gone_announced = true;
                self.toast = Some(popup::Toast {
                    message: popup::POPUP_GONE.to_string(),
                    error: true,
                    ticks_left: popup::TOAST_ERR_TICKS,
                });
            }
            // A pure agent popup names no needs-you item, so the
            // gone check above never fires for it: when its row
            // leaves the snapshot the popup reads the unknown-agent
            // line and toasts it once, like the Needs-you path. It
            // never closes itself (ticket 1775).
            if pop.need_id.is_none()
                && pop
                    .agent_id
                    .as_deref()
                    .is_some_and(|id| crate::peek::row_for_id(self.snapshot.as_ref(), id).is_none())
                && !pop.gone_announced
            {
                pop.gone_announced = true;
                self.toast = Some(popup::Toast {
                    message: crate::words::UNKNOWN_AGENT.to_string(),
                    error: true,
                    ticks_left: popup::TOAST_ERR_TICKS,
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn app_with_snapshot() -> App {
        let mut app = App::default();
        app.snapshot = Some(Snapshot::default());
        app.footer = Some(Footer::Ok {
            age_s: 0,
            read_s: None,
        });
        app.selected = Some("agent-a9".to_string());
        // The test app polls the default base, like a real startup
        // against the default `--addr`.
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app
    }

    fn direct_doc_with_now(now: f64) -> Snapshot {
        let mut doc = snapshot_with_agent("agent-a9", "repo-a", 41, "worker");
        doc.fleet_header = Some(crate::model::FleetHeader {
            now: Some(now),
            ..Default::default()
        });
        doc.schema_version = crate::constants::BUILT_SCHEMA_VERSION;
        doc
    }

    #[test]
    fn direct_success_draws_the_fleet_with_no_api_contact() {
        // The API source is absent (no version answer, no HTTP
        // fetch): the local fleet still draws from the direct read.
        use crate::client::SnapshotFetch;
        let mut app = App::default();
        app.poll_s = 5;
        let effects = update(
            &mut app,
            Event::Started {
                version: None,
                fetch: Some(Ok(SnapshotFetch::Fresh {
                    snapshot: Box::new(direct_doc_with_now(1000.0)),
                    etag: None,
                    read_s: 0,
                })),
            },
        );
        assert!(effects.is_empty(), "a current schema re-checks nothing");
        assert_eq!(app.missed, 0);
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            }),
            "the fleet draws live with no API contact at all"
        );
        let rows = app.snapshot.as_ref().and_then(|doc| doc.agents.as_ref());
        assert!(matches!(rows, Some(crate::model::Section::Data(rows)) if rows.len() == 1));
    }

    #[test]
    fn api_failures_mid_run_leave_the_direct_fleet() {
        // Killing the API mid-run changes nothing on screen: peek,
        // timeline and version failures degrade their own panes, and
        // the directly-read agent list stays put with its live footer.
        use crate::client::SnapshotFetch;
        let mut app = App::default();
        app.poll_s = 5;
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(direct_doc_with_now(1000.0)),
                etag: None,
                read_s: 0,
            })),
        );
        update(&mut app, Event::Version { version: None });
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            }),
            "a dead version route keeps the live footer"
        );
        let rows = app.snapshot.as_ref().and_then(|doc| doc.agents.as_ref());
        assert!(matches!(rows, Some(crate::model::Section::Data(rows)) if rows.len() == 1));
    }

    #[test]
    fn direct_failure_names_what_failed_and_the_last_success() {
        // A failed direct read keeps the kept rows but never
        // presents them as current: the footer names the failure
        // with the last-success age.
        use crate::client::{ClientError, SnapshotFetch};
        let mut app = App::default();
        app.poll_s = 5;
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(direct_doc_with_now(1000.0)),
                etag: None,
                read_s: 0,
            })),
        );
        update(&mut app, Event::Tick { now_epoch_s: 1040 });
        app.note_fetch(Err(ClientError::Direct(
            "exit 3: nothing to report".to_string(),
        )));
        assert_eq!(
            app.footer,
            Some(Footer::DirectError {
                detail: "exit 3: nothing to report".to_string(),
                age_s: 40,
            }),
            "the failure names what failed and when data last read"
        );
        assert_eq!(app.missed, 1);
        let rows = app.snapshot.as_ref().and_then(|doc| doc.agents.as_ref());
        assert!(matches!(rows, Some(crate::model::Section::Data(rows)) if rows.len() == 1));
    }

    #[test]
    fn direct_failure_before_the_first_read_is_cold() {
        // No snapshot yet: the failure carries no age, and the cold
        // frame names the retry instead of an as-of line.
        use crate::client::ClientError;
        let mut app = App::default();
        app.poll_s = 5;
        app.footer = Some(Footer::Waiting {
            addr: crate::constants::DEFAULT_ADDR.to_string(),
        });
        app.note_fetch(Err(ClientError::Direct(
            "korapy not found on PATH".to_string(),
        )));
        assert_eq!(
            app.footer,
            Some(Footer::DirectError {
                detail: "korapy not found on PATH".to_string(),
                age_s: 0,
            })
        );
        assert!(app.snapshot.is_none());
    }

    #[test]
    fn q_quits_on_home_and_backs_out_elsewhere() {
        let mut home = app_with_snapshot();
        assert_eq!(
            update(&mut home, Event::Key { key: "q".into() }),
            vec![Effect::Quit(0)]
        );
        assert!(home.quit);
        let mut agent = app_with_snapshot();
        agent.screen = Screen::Agent;
        assert_eq!(
            update(&mut agent, Event::Key { key: "q".into() }),
            Vec::new()
        );
        assert_eq!(agent.screen, Screen::Home);
    }

    #[test]
    fn esc_never_quits() {
        let mut app = app_with_snapshot();
        app.screen = Screen::Agent;
        assert_eq!(
            update(&mut app, Event::Key { key: "Esc".into() }),
            Vec::new()
        );
        assert!(!app.quit);
    }

    #[test]
    fn esc_dismisses_the_limits_overlay_in_place() {
        // The overlay is one state bit with one resolver: Esc
        // through dispatch routes to the Home slot, staying on the
        // Limits pane with the overlay closed.
        let mut app = app_with_snapshot();
        app.home.focus = crate::layout::Pane::Limits;
        app.home.limits_overlay = true;
        assert_eq!(
            update(&mut app, Event::Key { key: "Esc".into() }),
            Vec::new()
        );
        assert!(!app.home.limits_overlay);
        assert_eq!(app.home.focus, crate::layout::Pane::Limits);
        assert!(!app.quit);
    }

    #[test]
    fn esc_closes_the_help_overlay_first_and_never_quits() {
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(app.home.show_help);
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(!app.home.show_help);
        assert!(!app.quit);
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn enter_on_needs_you_opens_one_merged_popup_first() {
        // Ticket 1553: Enter opens one modal popup with both merged
        // for a needs-you item that has an agent row (plus the peek
        // and timeline fetches when it opens); Enter inside opens the
        // full agent view.
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            agents: Some(Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                ..Default::default()
            }])),
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("agent-lost".to_string()),
                    ref_: Some("repo-a#41".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        app.selected = None;
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(
            press(&mut app, "Enter"),
            vec![
                Effect::FetchPeek {
                    id: "agent-a9".to_string(),
                    repo: "repo-a".to_string(),
                    number: 41,
                    role: Some("worker".to_string()),
                },
                Effect::FetchTimeline {
                    repo: "repo-a".to_string(),
                    number: 41,
                },
            ]
        );
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert!(app.popup.is_some(), "the first Enter opens the popup");
        assert_eq!(app.screen, Screen::Home, "the popup overlays Home");
        // Enter inside the agent popup opens the full-screen agent
        // view for the popup agent (which opens the peek pane too).
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agent);
        assert!(app.popup.is_none(), "the agent view closes the popup");
        assert!(app.peek.open, "the agent view opens the pane with it");
        // Esc closes the view back to Home; `q` there quits.
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.screen, Screen::Home);
        assert_eq!(
            press(&mut app, "q"),
            vec![Effect::Quit(0)],
            "back on Home, q quits"
        );
        assert!(app.quit);
    }

    #[test]
    fn enter_on_a_doctor_item_opens_the_popup() {
        // A doctor finding names no agent row, so Enter opens the
        // modal popup that shows its full why and do over Home.
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("doctor".to_string()),
                    ref_: Some("deps:example-tool".to_string()),
                    link: Some("#/limits".to_string()),
                    why: Some("example-tool is not installed".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(
            app.popup.is_some(),
            "Enter opens the popup, not the detail view"
        );
        assert_eq!(app.screen, Screen::Home, "the popup overlays Home");
        assert_eq!(
            app.popup.as_ref().and_then(|pop| pop.need_id.clone()),
            Some((
                "doctor".to_string(),
                "deps:example-tool".to_string(),
                "#/limits".to_string(),
            ))
        );
        // Esc closes the popup to Home; a following `q` quits there.
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.popup.is_none());
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn enter_on_a_decision_opens_the_popup_and_q_closes_it() {
        // The decision carries no agent row: Enter opens the modal
        // popup for the ticket, `q` closes it to Home, and the popup
        // stays read-only (no fetch, no write).
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(
            app.popup.is_some(),
            "Enter opens the popup, not the detail view"
        );
        assert_eq!(app.screen, Screen::Home, "the popup overlays Home");
        assert_eq!(
            app.popup.as_ref().and_then(|pop| pop.need_id.clone()),
            Some((
                "decision".to_string(),
                "repo-a#38".to_string(),
                "#/t/repo-a/38".to_string(),
            ))
        );
        // A decision with no options still answers with text:
        // `Enter` opens the discuss box on the first row, `Esc`
        // steps back with the draft kept, and a second `Esc`
        // closes the popup.
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Discuss,
            }]
        );
        assert!(app.popup.is_some(), "the popup stays open");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.popup.is_some(), "Esc leaves the box for the rows");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.popup.is_none(), "Esc closes the popup");
        // A fresh popup closes on `q` the same way.
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert!(app.popup.is_none());
        assert_eq!(app.screen, Screen::Home);
        assert!(!app.quit);
    }

    #[test]
    fn enter_on_a_merged_decision_confirms_instead_of_opening_the_agent_view() {
        // A Decision with a live agent row on its ticket opens one
        // Decision popup with both merged; `Enter` on an option row
        // walks the answer flow (the confirm line shows) instead of
        // opening the agent view, which stays one `a` press away on
        // the Agents screen.
        use crate::layout::Pane;
        use crate::model::{AgentRow, DecisionOption, NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-x".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(38),
                role: Some("worker".to_string()),
                ..Default::default()
            }])),
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    options: vec![DecisionOption {
                        number: Some(1),
                        text: Some("cache on disk".to_string()),
                        recommended: Some(true),
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(
            press(&mut app, "Enter"),
            vec![
                Effect::FetchPeek {
                    id: "agent-x".to_string(),
                    repo: "repo-a".to_string(),
                    number: 38,
                    role: Some("worker".to_string()),
                },
                Effect::FetchTimeline {
                    repo: "repo-a".to_string(),
                    number: 38,
                },
            ],
            "the merged popup fetches the agent peek and the timeline when it opens"
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.kind),
            Some(popup::PopupKind::Decision),
            "a Decision with an agent row stays a Decision popup"
        );
        assert_eq!(
            app.popup
                .as_ref()
                .and_then(|pop| pop.agent_id.clone())
                .as_deref(),
            Some("agent-x"),
            "the popup carries the merged agent row"
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            }),
            "Enter on the option row chooses instead of opening the agent view"
        );
        assert_eq!(app.screen, Screen::Home);
        assert!(
            app.popup.is_some(),
            "the popup stays open on the confirm line"
        );
    }

    #[test]
    fn popup_tabs_switch_tabs_and_reset_scroll() {
        // `Tab` / `Shift-Tab` switch Summary, Log and Peek; the Log
        // tab reads the snapshot ladder until the timeline answers.
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Summary),
            "a Decision opens on Summary"
        );
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Log)
        );
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Peek)
        );
        assert_eq!(press(&mut app, "Shift-Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Log)
        );
    }

    #[test]
    fn tab_onto_a_following_peek_parks_the_tail() {
        // Ticket 1790: a following Peek tab opens at the tail (the
        // newest entry visible under `following`), never the oldest
        // entry, and a late fetch lands on the tail too. A paused
        // pane still opens at the top, and leaving Peek parks the
        // top again.
        let mut app = app_with_snapshot();
        app.popup = Some(popup::Popup {
            kind: popup::PopupKind::Agent,
            tab: popup::PopupTab::Log,
            agent_id: Some("agent-a9".to_string()),
            ..Default::default()
        });
        app.peek.following = true;
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Peek)
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(popup::TAIL_SCROLL),
            "a following Peek tab parks the tail offset"
        );
        // Climbing from the park spends it: the reader moves up one
        // line instead of sticking on the huge offset.
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_ne!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(popup::TAIL_SCROLL),
            "a climb spends the parked tail"
        );
        // Leaving Peek parks the top again.
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Summary)
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(0),
            "leaving Peek resets to the top"
        );
        // A paused pane opens at the top: its title reads held, so
        // the tail would contradict it.
        app.peek.following = false;
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Peek)
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(0),
            "a paused Peek tab opens at the top"
        );
    }

    #[test]
    fn l_opens_the_popup_straight_on_the_log_tab() {
        // `L` opens the same target `Enter` would, with the Log tab
        // active; inside the popup `L` jumps back to Log from any
        // tab. Both park one timeline fetch for the ticket.
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        let timeline = || {
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        };
        assert_eq!(press(&mut app, "L"), timeline());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Log),
            "`L` opens straight on Log"
        );
        assert_eq!(
            app.popup
                .as_ref()
                .and_then(|pop| pop.log.as_ref())
                .map(|log| log.inflight),
            Some(true),
            "the open parks one fetch"
        );
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Peek)
        );
        assert_eq!(
            press(&mut app, "L"),
            Vec::new(),
            "no second park mid-flight"
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Log),
            "`L` jumps back to Log"
        );
    }

    #[test]
    fn g_then_k_moves_up_one_line_in_the_popup() {
        // `G` clamps to the drawn box's maximum scroll, so `k`
        // moves up one line from the bottom instead of sticking on
        // an unclamped huge offset the draw silently clips.
        let mut app = app_with_snapshot();
        app.home.view_width = 60;
        app.home.view_height = 20;
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(crate::model::Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            tickets: Some(crate::model::Section::Data(serde_json::json!([{
                "repo": "repo-a",
                "number": 38,
                "title": "Dig out the slow test",
                "project": "proj-a",
                "stage": "working",
                "round": 1,
                "blocked_by": [],
                "pull": null,
                "since": 1_794_091_336.0,
                "wait": null,
            }]))),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "L").len(),
            1,
            "`L` opens the Log tab and parks its fetch"
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.tab),
            Some(popup::PopupTab::Log)
        );
        assert_eq!(press(&mut app, "G"), Vec::new());
        let bottom = app.popup.as_ref().map(|pop| pop.scroll).unwrap_or(0);
        assert!(bottom > 0, "the Log tab overflows 60x20, got {bottom}");
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(bottom.saturating_sub(1)),
            "`k` moves up one line from `G`"
        );
    }

    #[test]
    fn timeline_fold_keeps_the_document_and_marks_failures() {
        // The Log tab fold stores the timeline answer under the open
        // ticket's generation; a failure (or a 404 miss) keeps the
        // snapshot ladder with the older-data note. A stale answer
        // for a closed popup is dropped.
        use crate::model::{Section, TimelineDoc};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        app.etag = Some("tag-1".to_string());
        assert_eq!(
            press(&mut app, "L"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        update(&mut app, Event::Tick { now_epoch_s: 1000 });
        assert!(app.tick_s == 1000);
        let doc = TimelineDoc {
            ref_: "repo-a#38".to_string(),
            ..Default::default()
        };
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Ok(Some(doc)),
            },
        );
        let log = app
            .popup
            .as_ref()
            .and_then(|pop| pop.log.as_ref())
            .expect("the log target reads");
        assert!(log.doc.is_some(), "the document folds in");
        assert!(!log.failed, "a good fetch clears the note");
        assert!(!log.inflight, "the fold releases the flight");
        assert_eq!(log.etag.as_deref(), Some("tag-1"));
        assert_eq!(log.fetched_at_s, Some(1000));
        // A failure keeps the ladder and marks older data.
        update(&mut app, Event::Tick { now_epoch_s: 1011 });
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Err(ClientError::Down("silent".to_string())),
            },
        );
        let log = app
            .popup
            .as_ref()
            .and_then(|pop| pop.log.as_ref())
            .expect("the log target reads");
        assert!(log.failed, "the failure marks older data");
        assert!(log.doc.is_some(), "the old document stays");
        // A stale answer for a closed popup is dropped.
        app.popup = None;
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Err(ClientError::Down("silent".to_string())),
            },
        );
    }

    #[test]
    fn timeline_fold_keeps_the_park_generation_on_mid_flight_regen() {
        // The fold keeps the generation the fetch went out under: a
        // snapshot regeneration mid-flight reads as a newer
        // generation (and refetches at once) instead of silently
        // adopting a stale document as current.
        use crate::model::{Section, TimelineDoc};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        app.etag = Some("tag-1".to_string());
        assert_eq!(
            press(&mut app, "L"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        update(&mut app, Event::Tick { now_epoch_s: 1000 });
        app.etag = Some("tag-2".to_string());
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Ok(Some(TimelineDoc::default())),
            },
        );
        assert_eq!(
            app.popup
                .as_ref()
                .and_then(|pop| pop.log.as_ref())
                .and_then(|log| log.etag.clone())
                .as_deref(),
            Some("tag-1"),
            "the fold keeps the park generation"
        );
        assert_eq!(
            update(&mut app, Event::Tick { now_epoch_s: 1001 }),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }],
            "the newer generation refetches at once"
        );
    }

    #[test]
    fn log_tab_paces_generation_changes_and_ten_seconds() {
        // The beat refetches while the popup stays open: a newer
        // snapshot generation refetches at once, otherwise at most
        // every 10 s. A folded fetch restarts the pace.
        use crate::model::{Section, TimelineDoc};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        app.etag = Some("tag-1".to_string());
        assert_eq!(
            press(&mut app, "L"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }],
            "the open parks the first fetch"
        );
        update(&mut app, Event::Tick { now_epoch_s: 1000 });
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Ok(Some(TimelineDoc::default())),
            },
        );
        // Same generation inside 10 s: quiet.
        assert_eq!(
            update(&mut app, Event::Tick { now_epoch_s: 1005 }),
            Vec::new()
        );
        // A newer generation refetches at once.
        app.etag = Some("tag-2".to_string());
        assert_eq!(
            update(&mut app, Event::Tick { now_epoch_s: 1006 }),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        update(
            &mut app,
            Event::TimelineFetched {
                repo: "repo-a".to_string(),
                number: 38,
                result: Err(ClientError::Down("silent".to_string())),
            },
        );
        // Same generation inside 10 s of the failed fetch: quiet.
        assert_eq!(
            update(&mut app, Event::Tick { now_epoch_s: 1010 }),
            Vec::new()
        );
        // Ten seconds on: refetch.
        assert_eq!(
            update(&mut app, Event::Tick { now_epoch_s: 1016 }),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
    }

    #[test]
    fn popup_digit_picks_option_and_enter_confirms_then_sends() {
        // `1` picks the option (the confirm line shows); `Enter`
        // sends through `korapy answer` with argv only, never a
        // shell string; the answer fold toasts the result and
        // resets the popup to its rows. A second `Enter` while the
        // run is out is the same send, not a second one.
        use crate::model::{DecisionOption, NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    options: vec![
                        DecisionOption {
                            number: Some(1),
                            text: Some("ship it".to_string()),
                            recommended: Some(false),
                        },
                        DecisionOption {
                            number: Some(2),
                            text: Some("hold it".to_string()),
                            recommended: Some(true),
                        },
                    ],
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        // The recommended option pre-selects.
        assert_eq!(app.popup.as_ref().map(|pop| pop.option_idx), Some(1));
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(app.popup.as_ref().map(|pop| pop.option_idx), Some(0));
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            }),
            "the digit shows the confirm line"
        );
        // `Esc` steps back to the rows with no send.
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Pick),
            "Esc cancels the confirm"
        );
        // Pick again and send: argv only, never a shell string.
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::RunAnswer {
                seq: 0,
                argv: vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "1".to_string()
                ],
            }],
            "Enter sends the picked option"
        );
        assert!(app.answer_inflight.is_some());
        // A second `Enter` while the run is out sends nothing.
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        // The answer fold toasts the result, drops the draft and
        // resets the rows. No agent row names the ticket, so no
        // nudge goes out.
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 0,
                        stdout: "answered repo-a#38".to_string(),
                        stderr: String::new(),
                    },
                }
            ),
            vec![Effect::DraftDelete {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }],
            "a posted answer drops its draft with no nudge"
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("answered repo-a#38 with option 1")
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Pick)
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.popup.is_none(), "Esc closes the popup");
    }

    #[test]
    fn confirm_modes_ignore_stray_keys() {
        // Without bracketed paste a terminal leaks pasted text as
        // keystrokes: on an armed confirm only the send, the step
        // back and the note key may act (`Ctrl-C` still quits), so
        // no stray `y`, `q` or `k` copies, closes or moves.
        use crate::model::{DecisionOption, NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    options: vec![
                        DecisionOption {
                            number: Some(1),
                            text: Some("ship it".to_string()),
                            recommended: Some(false),
                        },
                        DecisionOption {
                            number: Some(2),
                            text: Some("hold it".to_string()),
                            recommended: Some(true),
                        },
                    ],
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        let _ = press(&mut app, "Enter");
        assert!(app.popup.is_some(), "Enter opens the popup");
        assert_eq!(press(&mut app, "1"), Vec::new());
        let confirm = |app: &App| app.popup.as_ref().map(|pop| pop.answer_mode.clone());
        assert_eq!(
            confirm(&app),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            }),
            "the digit arms the confirm"
        );
        // `y` copies nothing, `q` closes nothing, `k`/`j` move
        // nothing, and neither refetch, help, digits nor the boxes
        // answer a pasted fragment.
        for stray in ["y", "Y", "q", "k", "j", "r", "?", "L", "2", "d", "o", "Tab"] {
            assert_eq!(
                press(&mut app, stray),
                Vec::new(),
                "{stray:?} stays quiet on the confirm"
            );
        }
        assert!(app.popup.is_some(), "no stray key closed the popup");
        assert_eq!(
            confirm(&app),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            })
        );
        assert!(
            app.popup.as_ref().is_none_or(|pop| !pop.help_in_popup),
            "no stray key opened help"
        );
        // The note key still opens the note box, and `Esc` still
        // steps back to the rows.
        assert_eq!(press(&mut app, "m"), Vec::new());
        assert!(matches!(
            confirm(&app),
            Some(popup::AnswerMode::Edit { .. })
        ));
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            confirm(&app),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            })
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(confirm(&app), Some(popup::AnswerMode::Pick));
        // The typed confirm swallows strays the same way, while
        // `Enter` still sends. Opening the box loads the draft and
        // typing saves it, so only the mode is pinned here.
        let _ = press(&mut app, "o");
        assert!(matches!(
            confirm(&app),
            Some(popup::AnswerMode::Edit { .. })
        ));
        let _ = press(&mut app, "h");
        let _ = press(&mut app, "i");
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(matches!(
            confirm(&app),
            Some(popup::AnswerMode::ConfirmTyped { .. })
        ));
        for stray in ["y", "q", "k", "m"] {
            assert_eq!(
                press(&mut app, stray),
                Vec::new(),
                "{stray:?} stays quiet on the typed confirm"
            );
        }
        assert!(matches!(
            confirm(&app),
            Some(popup::AnswerMode::ConfirmTyped { .. })
        ));
        assert!(
            press(&mut app, "Enter")
                .iter()
                .any(|effect| matches!(effect, Effect::RunAnswer { .. })),
            "Enter still sends the typed text"
        );
    }

    #[test]
    fn popup_follows_the_identity_after_a_reorder() {
        // Two decisions listed: the popup opens on cursor 0, then a
        // refetch swaps the rows. The answer rows, the digit pick
        // and the sent argv still name the open-time ticket, never
        // the row the cursor now sits on.
        use crate::model::{DecisionOption, NeedsYouItem, Section};
        let first = NeedsYouItem {
            kind: Some("decision".to_string()),
            ref_: Some("repo-a#38".to_string()),
            link: Some("#/t/repo-a/38".to_string()),
            options: vec![
                DecisionOption {
                    number: Some(1),
                    text: Some("cache on disk".to_string()),
                    recommended: Some(true),
                },
                DecisionOption {
                    number: Some(2),
                    text: Some("cache in memory".to_string()),
                    recommended: Some(false),
                },
            ],
            ..Default::default()
        };
        let second = NeedsYouItem {
            kind: Some("decision".to_string()),
            ref_: Some("repo-a#39".to_string()),
            link: Some("#/t/repo-a/39".to_string()),
            options: vec![DecisionOption {
                number: Some(1),
                text: Some("something else".to_string()),
                recommended: Some(true),
            }],
            ..Default::default()
        };
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![first.clone(), second.clone()],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(app.popup.is_some());
        // The refetch reorders: cursor 0 now names the other ticket.
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![second.clone(), first.clone()],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            popup_answer_rows(&app).len(),
            4,
            "the rows follow the identity, not the cursor row"
        );
        assert_eq!(press(&mut app, "2"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.option_idx),
            Some(1),
            "the digit picks the open-time ticket's option"
        );
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::RunAnswer {
                seq: 0,
                argv: vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "2".to_string()
                ],
            }],
            "the sent argv names the open-time ticket"
        );
    }

    #[test]
    fn popup_digit_past_the_option_count_picks_nothing() {
        // Two options: `9` leaves the pre-select alone. A Decision
        // with no options takes no pick either: `1` is not `<= 0`.
        use crate::model::{DecisionOption, NeedsYouItem, Section};
        let option = |text: &str, recommended: bool| DecisionOption {
            number: Some(1),
            text: Some(text.to_string()),
            recommended: Some(recommended),
        };
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    options: vec![
                        option("cache on disk", false),
                        option("cache in memory", true),
                    ],
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert_eq!(app.popup.as_ref().map(|pop| pop.option_idx), Some(1));
        assert_eq!(press(&mut app, "9"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.option_idx),
            Some(1),
            "a digit past the count picks nothing"
        );
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.option_idx),
            Some(1),
            "a digit with no options picks nothing"
        );
    }

    /// One Decision popup over a canned ticket: `options` are
    /// `(number, text, recommended)`, `labels` ride the item, and
    /// `agent` adds a live row on the same ticket (a merged popup,
    /// so a posted answer nudges). Returns the app with the popup
    /// open on its Summary tab.
    fn decision_popup(options: Vec<(i64, &str, bool)>, labels: Vec<&str>, agent: bool) -> App {
        use crate::model::{AgentRow, DecisionOption, NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        let agents = if agent {
            Some(Section::Data(vec![AgentRow {
                id: Some("agent-1".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(38),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            }]))
        } else {
            None
        };
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    project: Some("proj-a".to_string()),
                    options: options
                        .into_iter()
                        .map(|(number, text, recommended)| DecisionOption {
                            number: Some(number),
                            text: Some(text.to_string()),
                            recommended: Some(recommended),
                        })
                        .collect(),
                    labels: labels.into_iter().map(str::to_string).collect(),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            agents,
            ..Default::default()
        });
        let opened = press(&mut app, "Enter");
        assert!(
            opened
                .iter()
                .any(|effect| matches!(effect, Effect::FetchTimeline { .. })),
            "Enter opens the decision popup, got {opened:?}"
        );
        assert!(app.popup.is_some());
        app
    }

    fn answer_done_ok(seq: u64) -> Event {
        Event::AnswerDone {
            seq,
            result: AnswerRunResult::Ran {
                code: 0,
                stdout: "answered repo-a#38".to_string(),
                stderr: String::new(),
            },
        }
    }

    fn answer_done_code(seq: u64, code: i32) -> Event {
        // A silent refusal: no output lines, so the toast keeps the
        // bare exit code. Tests with a reason build their own event.
        Event::AnswerDone {
            seq,
            result: AnswerRunResult::Ran {
                code,
                stdout: String::new(),
                stderr: String::new(),
            },
        }
    }

    #[test]
    fn answer_refuses_on_a_dead_server_and_a_failed_direct_read() {
        // Dead servers and failed direct reads refuse with a
        // visible sentence naming why and when: the decision shown
        // may already be answered or changed. The direct failure
        // names what failed, never a server. Nothing runs.
        for (footer, why, when) in [
            (
                Footer::Down {
                    age_s: 60,
                    addr: None,
                },
                "server down",
                "1m",
            ),
            (
                Footer::DirectError {
                    detail: "exit 3: nothing to report".to_string(),
                    age_s: 60,
                },
                "snapshot read failed (exit 3: nothing to report)",
                "1m",
            ),
        ] {
            let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
            app.footer = Some(footer);
            assert_eq!(press(&mut app, "1"), Vec::new());
            assert_eq!(press(&mut app, "Enter"), Vec::new());
            let toast = app
                .toast
                .as_ref()
                .map(|toast| toast.message.clone())
                .unwrap_or_default();
            assert!(
                toast.contains(why) && toast.contains(when),
                "refusal names why and when, got {toast:?}"
            );
            assert!(app.answer_inflight.is_none(), "refused sends never run");
        }
    }

    #[test]
    fn answer_refuses_a_stale_live_read() {
        // A live footer older than the answer bound refuses too:
        // the screen may have missed refetches behind it.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        app.footer = Some(Footer::Ok {
            age_s: popup::ANSWER_STALE_AFTER_S + 1,
            read_s: None,
        });
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(
            app.toast
                .as_ref()
                .is_some_and(|toast| toast.message.contains("refetch first")),
            "stale refusal names the refetch"
        );
        assert!(app.answer_inflight.is_none());
    }

    #[test]
    fn answer_refused_with_each_exit_code() {
        // A refused run toasts its exit code and sends nothing more.
        // An option-only failure keeps the exit toast: there are no
        // words to keep.
        for code in [1, 3, 4] {
            let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
            assert_eq!(press(&mut app, "1"), Vec::new());
            let effects = press(&mut app, "Enter");
            assert!(
                effects
                    .iter()
                    .any(|effect| matches!(effect, Effect::RunAnswer { .. })),
                "the send runs first, got {effects:?}"
            );
            assert_eq!(update(&mut app, answer_done_code(0, code)), Vec::new());
            let want = format!("answer failed: exit {code}");
            assert_eq!(
                app.toast.as_ref().map(|toast| toast.message.as_str()),
                Some(want.as_str()),
                "exit {code} toasts its code"
            );
        }
    }

    #[test]
    fn answer_without_korapy_shows_the_exact_command() {
        // No `korapy` on PATH runs nothing: the exact command shows
        // instead, so the maintainer can yank and run it elsewhere.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Failed(std::io::ErrorKind::NotFound),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("korapy answer repo-a#38 1"),
            "the missing binary shows the exact command"
        );
        // The mode stays: the maintainer retries once `korapy`
        // answers on PATH.
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: None
            })
        );
    }

    #[test]
    fn missing_korapy_yanks_the_scoped_command() {
        // With the server's ops root known, `y` yanks the same
        // `--root` the send carried, so it pastes runnable
        // elsewhere; the toast drops `--root`, so no absolute path
        // reaches the screen. The failed send stays on the armed
        // confirm, so `y` and `q` stay quiet there and `y` yanks
        // once `Esc` steps back to the rows.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        set_ops_root(&mut app, "/srv/ops");
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Failed(std::io::ErrorKind::NotFound),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("korapy answer repo-a#38 1")
        );
        assert_eq!(press(&mut app, "y"), Vec::new(), "`y` stays quiet");
        assert_eq!(press(&mut app, "q"), Vec::new(), "`q` stays quiet");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "korapy answer repo-a#38 1 --root=/srv/ops".to_string()
            )],
            "`y` on the rows yanks the scoped command"
        );
    }

    #[test]
    fn missing_korapy_toast_carries_no_absolute_path() {
        // The send scopes to the server's ops root, but the toast
        // names the bare command: no `--root`, no absolute path,
        // while the yank keeps the full scoped command.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        set_ops_root(&mut app, "/srv/old/ops");
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Failed(std::io::ErrorKind::NotFound),
                }
            ),
            Vec::new()
        );
        let toast = app
            .toast
            .as_ref()
            .map(|toast| toast.message.clone())
            .unwrap_or_default();
        assert!(
            !toast.contains("--root") && !toast.contains('/'),
            "no scope or absolute path reaches the screen, got {toast:?}"
        );
        assert_eq!(press(&mut app, "y"), Vec::new(), "`y` stays quiet");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "korapy answer repo-a#38 1 --root=/srv/old/ops".to_string()
            )],
            "`y` on the rows still yanks the full scoped command"
        );
    }

    #[test]
    fn missing_korapy_yanks_the_sent_scope_after_a_snapshot_refresh() {
        // The send scoped to the ops root the snapshot named when
        // it went out: a refresh to a different root before the
        // failure folds must not move `y` onto a command that was
        // never sent.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        set_ops_root(&mut app, "/srv/old/ops");
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        set_ops_root(&mut app, "/srv/new/ops");
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Failed(std::io::ErrorKind::NotFound),
                }
            ),
            Vec::new()
        );
        assert_eq!(press(&mut app, "y"), Vec::new(), "`y` stays quiet");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "korapy answer repo-a#38 1 --root=/srv/old/ops".to_string()
            )],
            "`y` yanks the sent scope, not the refreshed one"
        );
    }

    #[test]
    fn failed_send_leaves_the_confirm_armed_and_quiet() {
        // No `korapy` on PATH shows the exact command on the armed
        // confirm so it reads on screen: `y` and `q` stay quiet
        // there, `Esc` steps back, and `y` on the rows yanks the
        // shown command. A newer toast retires the command and `y`
        // on the rows falls back to the URL.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Failed(std::io::ErrorKind::NotFound),
                }
            ),
            Vec::new()
        );
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Confirm { .. })
            ),
            "the failed send stays on the confirm"
        );
        assert_eq!(press(&mut app, "y"), Vec::new(), "`y` stays quiet");
        assert_eq!(press(&mut app, "q"), Vec::new(), "`q` stays quiet");
        assert!(app.popup.is_some(), "no stray key closed the popup");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank("korapy answer repo-a#38 1".to_string())],
            "`y` on the rows yanks the shown command"
        );
        // A newer toast retires the command: `y` yanks the URL.
        app.toast = Some(popup::Toast {
            message: "refetching".to_string(),
            error: false,
            ticks_left: popup::TOAST_OK_TICKS,
        });
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/38".to_string()
            )],
            "a replaced toast falls back to the ticket URL"
        );
    }

    #[test]
    fn note_key_stays_quiet_while_a_send_is_in_flight() {
        // `Enter` on the confirm starts the post without `--message`;
        // `m` while it is out opens nothing, types nothing and sends
        // nothing: a late note would read as kept on screen while
        // the worker never sees it. `Enter` stays debounced to the
        // same send.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        let sent = press(&mut app, "Enter");
        let argv = sent
            .iter()
            .find_map(|effect| match effect {
                Effect::RunAnswer { argv, .. } => Some(argv.clone()),
                _ => None,
            })
            .expect("Enter sends the picked option");
        assert!(
            !argv.iter().any(|arg| arg == "--message"),
            "no note rides the send, got {argv:?}"
        );
        assert!(
            app.answer_inflight.is_some(),
            "the post is in flight while the worker runs"
        );
        assert_eq!(
            press(&mut app, "m"),
            Vec::new(),
            "`m` opens no note box mid-flight"
        );
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Confirm { .. })
            ),
            "the confirm stays armed, no box opened"
        );
        for stray in ["h", "i", "y", "q"] {
            assert_eq!(
                press(&mut app, stray),
                Vec::new(),
                "{stray:?} stays quiet mid-flight"
            );
        }
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Confirm { .. })
            ),
            "no stray key left the armed confirm"
        );
        assert_eq!(
            press(&mut app, "Enter"),
            Vec::new(),
            "Enter mid-flight is the same send, not a second"
        );
    }

    #[test]
    fn second_answer_stays_quiet_while_a_send_is_in_flight() {
        // `Esc` mid-flight steps back to the rows, but the post is
        // still out: `o`, `d`, a digit, `m` and `Enter` must open
        // and arm nothing, or the second answer is swallowed as a
        // duplicate of the first with no draft kept.
        let mut app = decision_popup(
            vec![(1, "ship it", false), (2, "hold it", true)],
            vec![],
            false,
        );
        assert_eq!(press(&mut app, "1"), Vec::new());
        let sent = press(&mut app, "Enter");
        assert!(
            sent.iter()
                .any(|effect| matches!(effect, Effect::RunAnswer { .. })),
            "Enter sends the picked option, got {sent:?}"
        );
        assert!(
            app.answer_inflight.is_some(),
            "the post is in flight while the worker runs"
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Pick)
            ),
            "Esc steps back to the rows"
        );
        for key in ["o", "d", "2", "m", "Enter"] {
            assert_eq!(
                press(&mut app, key),
                Vec::new(),
                "{key:?} starts no second answer mid-flight"
            );
        }
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::Pick)
            ),
            "the rows never armed a confirm mid-flight"
        );
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.answer_text.is_empty()),
            "no box collected words mid-flight"
        );
        assert!(app.popup.is_some(), "no key closed the popup");
    }

    #[test]
    fn answer_posts_and_a_stale_answer_changes_nothing() {
        // A posted option answer toasts, drops its draft and resets
        // the rows. An answer for a superseded send changes nothing.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { seq: 0, .. })));
        assert_eq!(
            update(&mut app, answer_done_ok(9)),
            Vec::new(),
            "a stale answer changes nothing"
        );
        assert!(app.toast.is_none());
        assert_eq!(
            update(&mut app, answer_done_ok(0)),
            vec![Effect::DraftDelete {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("answered repo-a#38 with option 1")
        );
    }

    #[test]
    fn answer_without_a_ticket_ref_says_so() {
        // A ref no argv builds around refuses in words, never a
        // silent no-op and never a missing row.
        use crate::model::{NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("not-a-ticket".to_string()),
                    link: Some("#/t/not-a-ticket".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        // A ref no timeline reads still opens the popup (there is
        // simply nothing to fetch for it).
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(app.popup.is_some());
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "not-a-ticket".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            press(&mut app, "x"),
            vec![Effect::DraftSave {
                reference: "not-a-ticket".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }]
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(words::CANNOT_ANSWER_HERE),
            "an unresolvable ref says so in words"
        );
        assert!(app.answer_inflight.is_none());
    }

    #[test]
    fn risky_ticket_shows_the_confirm_screen_and_never_sends() {
        // A `security` label shows the confirm screen printing why
        // instead of building a send. `Enter` sends nothing, stray
        // keys (`y`, `q`) stay quiet, `Esc` steps back.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec!["security"], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::ConfirmRisky { .. })
            ),
            "the risky pick lands the confirm screen"
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new(), "Enter never sends");
        assert!(app.answer_inflight.is_none());
        assert_eq!(press(&mut app, "y"), Vec::new(), "`y` stays quiet");
        assert_eq!(press(&mut app, "q"), Vec::new(), "`q` stays quiet");
        assert!(
            matches!(
                app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
                Some(popup::AnswerMode::ConfirmRisky { .. })
            ),
            "no stray key left the screen"
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Pick),
            "Esc steps back to the rows"
        );
    }

    #[test]
    fn discuss_box_asks_without_removing_the_label() {
        // `d` opens the discuss box (loading the kept draft when one
        // waits); `Enter` moves to the confirm line, `Enter` sends
        // with `--discuss` and no `--message` when no text was typed; the
        // fold toasts the wait and drops the draft with no nudge.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "d"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Discuss,
            }]
        );
        // A load for a box with typed text changes nothing.
        // (Typing saves the draft; the assertion below pins it.)
        assert_eq!(
            press(&mut app, "x"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Discuss,
                text: "x".to_string(),
            }]
        );
        assert_eq!(
            update(
                &mut app,
                Event::DraftLoaded {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Discuss,
                    text: Some("kept words".to_string()),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_text.clone()),
            Some("x".to_string()),
            "the draft never clobbers newer words"
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::ConfirmTyped { discuss: true })
        );
        let effects = press(&mut app, "Enter");
        assert_eq!(
            effects,
            vec![
                Effect::DraftSave {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Discuss,
                    text: "x".to_string(),
                },
                Effect::RunAnswer {
                    seq: 0,
                    argv: vec![
                        "answer".to_string(),
                        "repo-a#38".to_string(),
                        "--message=x".to_string(),
                        "--discuss".to_string(),
                    ],
                }
            ]
        );
        assert_eq!(
            update(&mut app, answer_done_ok(0)),
            vec![Effect::DraftDelete {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Discuss,
            }]
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("asked on repo-a#38, still waiting")
        );
    }

    #[test]
    fn own_box_answers_with_free_text_and_keeps_it_on_failure() {
        // `o` opens the own-answer box; the send carries `--message`; a
        // refused run toasts the kept draft with its cause and saves the
        // words, so the next open restores them.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            update(
                &mut app,
                Event::DraftLoaded {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    text: Some("hold on".to_string()),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_text.clone()),
            Some("hold on".to_string())
        );
        assert!(
            app.popup.as_ref().is_some_and(|pop| pop.draft_restored),
            "the restore names itself"
        );
        // Every keystroke saves the draft in order.
        let mut text = "hold on".to_string();
        for key in [" ", "m", "o", "r", "e"] {
            text.push_str(key);
            assert_eq!(
                press(&mut app, key),
                vec![Effect::DraftSave {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    text: text.clone(),
                }],
                "typing {key:?} saves in order"
            );
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        let effects = press(&mut app, "Enter");
        assert!(
            effects.iter().any(|effect| matches!(
                effect,
                Effect::RunAnswer { argv, .. } if argv == &vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "--message=hold on more".to_string(),
                ]
            )),
            "the typed answer sends with --message, got {effects:?}"
        );
        assert_eq!(
            update(&mut app, answer_done_code(0, 3)),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "hold on more".to_string(),
            }],
            "a refused typed send keeps its draft"
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_kept_cause("exit 3"))
        );
        // `Esc` keeps the draft and steps back to the rows.
        assert_eq!(
            press(&mut app, "Esc"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "hold on more".to_string(),
            }]
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Pick)
        );
    }

    #[test]
    fn failed_post_corrects_the_kept_toast_when_the_save_fails() {
        // A failed post promises the draft before the write lands;
        // the save outcome folds back, and a save that never lands
        // corrects the toast instead of claiming words kept. The
        // failing save here runs against a set-but-relative state
        // base, which resolves to no draft file, so the test writes
        // nowhere.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            press(&mut app, "x"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }]
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        let effects = press(&mut app, "Enter");
        assert!(
            effects.iter().any(|effect| matches!(
                effect,
                Effect::RunAnswer { argv, .. } if argv == &vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "--message=x".to_string(),
                ]
            )),
            "the typed answer sends with --message, got {effects:?}"
        );
        assert_eq!(
            update(&mut app, answer_done_code(0, 3)),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }],
            "a refused typed send keeps its draft"
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_kept_cause("exit 3"))
        );
        assert_eq!(
            app.draft_promise,
            Some(DraftPromise {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                message: words::draft_kept_cause("exit 3"),
                cause: "exit 3".to_string(),
            }),
            "the toast promises this save"
        );
        // Another box's failed save never rewrites this toast: the
        // promise still names the answer save.
        assert_eq!(
            update(
                &mut app,
                Event::DraftSaved {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Discuss,
                    saved: false,
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_kept_cause("exit 3"))
        );
        assert!(
            app.draft_promise.is_some(),
            "a foreign save never consumes the promise"
        );
        // A landed save keeps the promise as toasted, without
        // consuming it out from under a newer failure's words.
        assert_eq!(
            update(
                &mut app,
                Event::DraftSaved {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    saved: true,
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_kept_cause("exit 3"))
        );
        assert!(
            app.draft_promise.is_some(),
            "a landed save never consumes the promise"
        );
        // A set-but-relative state base resolves to no draft file,
        // so the failed-post save lands nowhere.
        let unusable = crate::drafts::Env {
            korapy_state: Some("relative".to_string()),
            xdg_state_home: None,
            home: None,
        };
        let outcome = crate::drafts::save(
            "repo-a#38",
            crate::drafts::DraftKind::Answer,
            &unusable,
            "x",
        );
        assert!(outcome.is_err(), "a set-but-relative base saves to no file");
        assert_eq!(
            update(
                &mut app,
                Event::DraftSaved {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    saved: outcome.is_ok(),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_not_kept_cause("exit 3")),
            "the toast corrects itself instead of claiming words kept"
        );
        assert_eq!(app.draft_promise, None, "a correction consumes the promise");
        // A second failure never rewinds the corrected toast.
        assert_eq!(
            update(
                &mut app,
                Event::DraftSaved {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    saved: false,
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_not_kept_cause("exit 3"))
        );
    }

    #[test]
    fn failed_save_corrects_an_unparseable_kept_toast_from_the_promise() {
        // The promise carries the cause, so a kept toast that no
        // longer parses (a later format change, an unbalanced cause)
        // still corrects instead of claiming words kept: the parse
        // alone left the promise unconsumed and the toast promising
        // words that never landed.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        let kept = "failed, draft kept: exit 3".to_string();
        app.toast = Some(popup::Toast {
            message: kept.clone(),
            error: true,
            ticks_left: popup::TOAST_ERR_TICKS,
        });
        app.draft_promise = Some(DraftPromise {
            reference: "repo-a#38".to_string(),
            kind: crate::drafts::DraftKind::Answer,
            message: kept,
            cause: "exit 3".to_string(),
        });
        assert_eq!(
            update(
                &mut app,
                Event::DraftSaved {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    saved: false,
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::draft_not_kept_cause("exit 3")),
            "an unparseable kept toast still corrects from the carried cause"
        );
        assert_eq!(app.draft_promise, None, "a correction consumes the promise");
    }

    #[test]
    fn paste_lands_literally_and_never_sends() {
        // A paste with newlines and the letters `d`, `o`, `r`, `y`
        // produces zero sends: bracketed paste inserts the text
        // literally into the box instead of firing keys (`Enter`
        // per line, `d` opening discuss, `r` refetching).
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        let pasted = "typed\npasted line\nd o r y";
        let effects = update(
            &mut app,
            Event::Paste {
                text: pasted.to_string(),
            },
        );
        assert!(
            !effects
                .iter()
                .any(|effect| matches!(effect, Effect::RunAnswer { .. } | Effect::FetchSnapshot)),
            "a paste never sends or refetches, got {effects:?}"
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_text.clone()),
            Some(pasted.to_string()),
            "the pasted text lands intact, newlines included"
        );
        // A paste with no box open changes nothing at all.
        let mut idle = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            update(
                &mut idle,
                Event::Paste {
                    text: "d\no\nr\ny\n".to_string(),
                }
            ),
            Vec::new()
        );
        assert!(
            idle.popup
                .as_ref()
                .is_some_and(|pop| matches!(pop.answer_mode, popup::AnswerMode::Pick)),
            "a paste on the rows picks nothing"
        );
    }

    #[test]
    fn burst_of_fast_enters_sends_once() {
        // One send at a time: an `Enter` while the run is out is
        // the same send, not a second, on the confirm line and on
        // the typed confirm alike.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        let first = press(&mut app, "Enter");
        assert_eq!(
            first
                .iter()
                .filter(|effect| matches!(effect, Effect::RunAnswer { .. }))
                .count(),
            1,
            "the first Enter sends, got {first:?}"
        );
        assert_eq!(
            press(&mut app, "Enter"),
            Vec::new(),
            "the reflex Enter while the run is out sends nothing"
        );
        // The typed confirm holds the same gate.
        let mut typed = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut typed, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            press(&mut typed, "x"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }]
        );
        assert_eq!(press(&mut typed, "Enter"), Vec::new());
        let sends = press(&mut typed, "Enter")
            .into_iter()
            .filter(|effect| matches!(effect, Effect::RunAnswer { .. }))
            .count();
        assert_eq!(sends, 1, "the typed confirm sends once");
        assert_eq!(
            press(&mut typed, "Enter"),
            Vec::new(),
            "the reflex typed Enter sends nothing"
        );
    }

    #[test]
    fn note_rides_with_the_pick_as_message() {
        // `m` on the confirm line opens the note box (loading no
        // draft); `Enter` keeps the note on the confirm line and
        // `Enter` sends the pick plus `--message`.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(
            press(&mut app, "m"),
            Vec::new(),
            "the note box opens with no load"
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Edit {
                target: popup::EditTarget::Note { number: 1 }
            })
        );
        assert_eq!(
            press(&mut app, "x"),
            Vec::new(),
            "typing a note saves no draft"
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: Some("x".to_string()),
            }),
            "Enter keeps the note on the confirm line"
        );
        let sends: Vec<Effect> = press(&mut app, "Enter")
            .into_iter()
            .filter(|effect| matches!(effect, Effect::RunAnswer { .. }))
            .collect();
        assert_eq!(
            sends,
            vec![Effect::RunAnswer {
                seq: 0,
                argv: vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "1".to_string(),
                    "--message=x".to_string(),
                ],
            }],
            "the pick sends with its note as --message"
        );
        // `Esc` in the note box keeps its words on the confirm
        // line instead of dropping them.
        let mut kept = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut kept, "1"), Vec::new());
        assert_eq!(press(&mut kept, "m"), Vec::new());
        assert_eq!(press(&mut kept, "y"), Vec::new());
        assert_eq!(press(&mut kept, "Esc"), Vec::new());
        assert_eq!(
            kept.popup.as_ref().map(|pop| pop.answer_mode.clone()),
            Some(popup::AnswerMode::Confirm {
                number: 1,
                note: Some("y".to_string()),
            }),
            "Esc keeps the note on the confirm line"
        );
        assert!(
            kept.popup
                .as_ref()
                .is_some_and(|pop| pop.answer_text.is_empty()),
            "the buffer clears, so the note never leaks into a draft"
        );
    }

    #[test]
    fn refused_post_with_no_project_names_the_ticket_and_keeps_the_draft() {
        // A decision whose repo has no configured project: a
        // refused post reads the cannot-answer sentence carrying
        // the exit code (never a bare code and never silent), keeps
        // the draft with its cause, and `y` copies the ticket URL
        // while that sentence shows.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        if let Some(crate::model::Section::Data(needs)) =
            app.snapshot.as_mut().and_then(|doc| doc.needs_you.as_mut())
        {
            for item in &mut needs.items {
                item.project = None;
            }
        }
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert!(press(&mut app, "x")
            .iter()
            .any(|effect| matches!(effect, Effect::DraftSave { .. })));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(&mut app, answer_done_code(0, 4)),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }],
            "the refused typed send keeps its draft"
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("cannot answer from here: open the ticket (exit 4)"),
            "the refusal reads the sentence with the code"
        );
        assert_eq!(
            press(&mut app, "y"),
            Vec::new(),
            "`y` stays quiet on the refused confirm"
        );
        // Stepping back re-saves the kept draft, like leaving the
        // box did; `y` on the rows then copies the ticket URL.
        assert_eq!(
            press(&mut app, "Esc"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }]
        );
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/38".to_string()
            )],
            "`y` on the rows copies the ticket URL while the sentence shows"
        );
        // An option-only refusal on the same ticket reads the
        // sentence too, with no draft to keep.
        let mut bare = decision_popup(vec![(1, "ship it", true)], vec![], false);
        if let Some(crate::model::Section::Data(needs)) = bare
            .snapshot
            .as_mut()
            .and_then(|doc| doc.needs_you.as_mut())
        {
            for item in &mut needs.items {
                item.project = None;
            }
        }
        assert_eq!(press(&mut bare, "1"), Vec::new());
        assert!(press(&mut bare, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(&mut bare, answer_done_code(0, 4)),
            Vec::new(),
            "an option-only refusal keeps no draft"
        );
        assert_eq!(
            bare.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("cannot answer from here: open the ticket (exit 4)")
        );
    }

    #[test]
    fn refused_post_with_no_project_names_a_hostile_cause() {
        // A decision whose repo has no configured project, refused
        // with hostile error text (escapes, an override, an absolute
        // path, a long run): the toast stays one clean line naming
        // the exit code and the reason's basename, the draft keeps
        // the typed words, and `y` on the rows copies the ticket
        // URL once `Esc` steps back from the refused confirm.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        if let Some(crate::model::Section::Data(needs)) =
            app.snapshot.as_mut().and_then(|doc| doc.needs_you.as_mut())
        {
            for item in &mut needs.items {
                item.project = None;
            }
        }
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert!(press(&mut app, "x")
            .iter()
            .any(|effect| matches!(effect, Effect::DraftSave { .. })));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        let hostile = format!(
            "\u{1b}]0;evil gnp.exe\u{7} at /tmp/evil/ops/korapy.toml {}\u{202e}tail\n",
            "x".repeat(300)
        );
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 4,
                        stdout: String::new(),
                        stderr: hostile,
                    },
                }
            ),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }],
            "the refused typed send keeps its draft"
        );
        let toast = app
            .toast
            .as_ref()
            .map(|toast| toast.message.clone())
            .unwrap_or_default();
        assert!(
            toast.starts_with("cannot answer from here: open the ticket (exit 4: "),
            "the ticket action stays first with the code and reason after, got {toast:?}"
        );
        assert!(
            toast.contains("korapy.toml") && !toast.contains("/tmp/evil"),
            "the reason reads the basename, got {toast:?}"
        );
        for banned in ['\u{1b}', '\u{7}', '\u{202e}', '\n', '\r', '\t'] {
            assert!(
                !toast.contains(banned),
                "no control byte reaches the screen, got {toast:?}"
            );
        }
        assert_eq!(
            press(&mut app, "y"),
            Vec::new(),
            "`y` stays quiet on the refused confirm"
        );
        // Stepping back re-saves the kept draft; `y` on the rows
        // then copies the ticket URL while the sentence shows.
        assert_eq!(
            press(&mut app, "Esc"),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "x".to_string(),
            }]
        );
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/38".to_string()
            )],
            "`y` on the rows copies the ticket URL while the sentence shows"
        );
    }

    #[test]
    fn draft_load_for_the_other_kind_is_ignored() {
        // A discuss draft arriving while the answer box edits (and
        // back) changes nothing: each box restores only its own
        // words.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            update(
                &mut app,
                Event::DraftLoaded {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Discuss,
                    text: Some("why not both?".to_string()),
                }
            ),
            Vec::new()
        );
        assert!(
            app.popup
                .as_ref()
                .is_some_and(|pop| pop.answer_text.is_empty()),
            "a question never restores as an answer"
        );
        assert_eq!(
            update(
                &mut app,
                Event::DraftLoaded {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    text: Some("ship it".to_string()),
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.answer_text.clone()),
            Some("ship it".to_string()),
            "the box restores its own draft"
        );
    }

    #[test]
    fn posted_answer_nudges_the_waiting_agent() {
        // A merged Decision names a live agent row: the posted
        // answer nudges it, and the nudge fold names whether it
        // landed. The answer stands either way.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], true);
        assert!(popup_has_agent(&app));
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        let effects = update(&mut app, answer_done_ok(0));
        assert_eq!(
            effects.len(),
            2,
            "draft delete plus the nudge, got {effects:?}"
        );
        assert!(effects
            .iter()
            .any(|effect| matches!(effect, Effect::DraftDelete { .. })));
        let nudge = effects.iter().find_map(|effect| match effect {
            Effect::RunNudge { seq, argv } => Some((*seq, argv.clone())),
            _ => None,
        });
        let (seq, argv) = nudge.expect("a merged answer nudges");
        assert_eq!(seq, 0);
        assert_eq!(argv[0], "resume");
        assert_eq!(argv[1], "repo-a");
        assert_eq!(argv[2], "38");
        assert_eq!(
            update(&mut app, Event::NudgeDone { seq, ok: true }),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(words::POSTED_NUDGED)
        );
        assert!(
            app.answer_inflight.is_none(),
            "the nudge fold clears the send"
        );
        // A stale nudge changes nothing.
        app.toast = None;
        assert_eq!(
            update(&mut app, Event::NudgeDone { seq, ok: false }),
            Vec::new()
        );
        assert!(app.toast.is_none());
        // A missed nudge still stands: the screen says the loop
        // picks the answer up on the next pass.
        let mut missed = decision_popup(vec![(1, "ship it", true)], vec![], true);
        assert_eq!(press(&mut missed, "1"), Vec::new());
        assert!(press(&mut missed, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        let effects = update(&mut missed, answer_done_ok(0));
        let (nudge_seq, _) = effects
            .iter()
            .find_map(|effect| match effect {
                Effect::RunNudge { seq, .. } => Some((*seq, ())),
                _ => None,
            })
            .expect("the second answer nudges too");
        assert_eq!(
            update(
                &mut missed,
                Event::NudgeDone {
                    seq: nudge_seq,
                    ok: false
                }
            ),
            Vec::new()
        );
        assert_eq!(
            missed.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(words::POSTED_NEXT_PASS)
        );
    }

    /// The connected server's ops root, for one send test: the
    /// snapshot names it, so the argv must scope to it.
    fn set_ops_root(app: &mut App, root: &str) {
        app.snapshot.as_mut().unwrap().fleet_header = Some(crate::model::FleetHeader {
            ops_root: Some(root.to_string()),
            ..Default::default()
        });
    }

    #[test]
    fn sends_carry_the_servers_ops_root() {
        // The answer and the nudge share the one resolver: both
        // scope to the snapshot's ops root instead of the TUI's
        // working directory.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], true);
        set_ops_root(&mut app, "/srv/ops");
        assert_eq!(press(&mut app, "1"), Vec::new());
        let effects = press(&mut app, "Enter");
        assert!(
            effects.iter().any(|effect| matches!(
                effect,
                Effect::RunAnswer { argv, .. } if argv.last().is_some_and(|last| last == "--root=/srv/ops")
            )),
            "the answer scopes to the server root, got {effects:?}"
        );
        let effects = update(&mut app, answer_done_ok(0));
        assert!(
            effects.iter().any(|effect| match effect {
                Effect::RunNudge { argv, .. } => argv.contains(&"--root=/srv/ops".to_string()),
                _ => false,
            }),
            "the nudge scopes to the server root too, got {effects:?}"
        );
    }

    #[test]
    fn the_nudge_reuses_the_sends_scope_after_a_refresh() {
        // A post landing after the snapshot refreshed nudges the
        // waiting agent at the ops root the answer used, not the
        // refreshed one.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], true);
        set_ops_root(&mut app, "/srv/old/ops");
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        set_ops_root(&mut app, "/srv/new/ops");
        let effects = update(&mut app, answer_done_ok(0));
        assert!(
            effects.iter().any(|effect| match effect {
                Effect::RunNudge { argv, .. } => argv.contains(&"--root=/srv/old/ops".to_string()),
                _ => false,
            }),
            "the nudge keeps the sent scope, got {effects:?}"
        );
    }

    #[test]
    fn old_servers_leave_the_send_on_the_working_directory() {
        // No ops root in the snapshot (an old server): both argv
        // stay bare, so the working directory decides, as today.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], true);
        assert!(app
            .snapshot
            .as_ref()
            .and_then(|doc| doc.fleet_header.as_ref())
            .is_none());
        assert_eq!(press(&mut app, "1"), Vec::new());
        let effects = press(&mut app, "Enter");
        assert!(
            effects.iter().any(|effect| matches!(
                effect,
                Effect::RunAnswer { argv, .. } if !argv.iter().any(|word| word.starts_with("--root"))
            )),
            "an old server sends bare, got {effects:?}"
        );
        let effects = update(&mut app, answer_done_ok(0));
        assert!(
            effects.iter().any(|effect| match effect {
                Effect::RunNudge { argv, .. } =>
                    !argv.iter().any(|word| word.starts_with("--root")),
                _ => false,
            }),
            "an old server nudges bare too, got {effects:?}"
        );
    }

    #[test]
    fn refused_option_send_toasts_the_commands_reason() {
        // Exit 3 with an error line: the toast names the reason and
        // keeps the exit code. An option-only failure has no words
        // to keep, so nothing saves.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 3,
                        stdout: String::new(),
                        stderr: "korapy: tracker unreachable\n".to_string(),
                    },
                }
            ),
            Vec::new()
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("answer failed: exit 3: korapy: tracker unreachable")
        );
    }

    #[test]
    fn refused_typed_send_toasts_its_reason_and_keeps_the_draft() {
        // Exit 4 with the ops-root message: the toast names the
        // reason with the exit code, and the typed words save as
        // the draft, so the next open restores them.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(
            press(&mut app, "o"),
            vec![Effect::DraftLoad {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
            }]
        );
        assert_eq!(
            update(
                &mut app,
                Event::DraftLoaded {
                    reference: "repo-a#38".to_string(),
                    kind: crate::drafts::DraftKind::Answer,
                    text: Some("hold on".to_string()),
                }
            ),
            Vec::new()
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 4,
                        stdout: String::new(),
                        stderr:
                            "korapy answer needs an ops root (korapy.toml): no korapy.toml upward\n"
                                .to_string(),
                    },
                }
            ),
            vec![Effect::DraftSave {
                reference: "repo-a#38".to_string(),
                kind: crate::drafts::DraftKind::Answer,
                text: "hold on".to_string(),
            }]
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("failed, draft kept (exit 4: korapy answer needs an ops root (korapy.toml): no korapy.toml upward)")
        );
    }

    #[test]
    fn refused_send_never_shows_absolute_paths() {
        // The --root refusal names the path on stderr: the toast
        // reads its basename, never the absolute path.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 4,
                        stdout: String::new(),
                        stderr: "korapy: no korapy.toml in --root /srv/old/ops\n".to_string(),
                    },
                }
            ),
            Vec::new()
        );
        let toast = app
            .toast
            .as_ref()
            .map(|toast| toast.message.clone())
            .unwrap_or_default();
        assert!(
            toast.contains("no korapy.toml in --root ops"),
            "the toast reads the basename, got {toast:?}"
        );
        assert!(
            !toast.contains("/srv/old/ops"),
            "no absolute path reaches the screen, got {toast:?}"
        );
    }

    #[test]
    fn refused_equals_send_never_shows_absolute_paths() {
        // An `--flag=value` refusal names the path after `=`: the
        // toast reads the basename, and no `/` reaches the screen.
        let mut app = decision_popup(vec![(1, "ship it", true)], vec![], false);
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert!(press(&mut app, "Enter")
            .iter()
            .any(|effect| matches!(effect, Effect::RunAnswer { .. })));
        assert_eq!(
            update(
                &mut app,
                Event::AnswerDone {
                    seq: 0,
                    result: AnswerRunResult::Ran {
                        code: 4,
                        stdout: String::new(),
                        stderr: "korapy: no korapy.toml in --root=/srv/old/ops\n".to_string(),
                    },
                }
            ),
            Vec::new()
        );
        let toast = app
            .toast
            .as_ref()
            .map(|toast| toast.message.clone())
            .unwrap_or_default();
        assert!(
            toast.contains("no korapy.toml in --root=ops"),
            "the toast reads the basename, got {toast:?}"
        );
        assert!(
            !toast.contains('/'),
            "no slash reaches the screen, got {toast:?}"
        );
    }

    #[test]
    fn popup_help_swallows_option_and_scroll_keys() {
        // `?` help in place: `j`, `k`, `Tab`, digits, `g`, `G`,
        // `Ctrl-d` and `r` do nothing (no move, no scroll, no
        // refetch, no toast); only `Esc`, `?` and `q` act.
        use crate::model::{DecisionOption, NeedsYouItem, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    options: vec![
                        DecisionOption {
                            number: Some(1),
                            text: Some("cache on disk".to_string()),
                            recommended: Some(false),
                        },
                        DecisionOption {
                            number: Some(2),
                            text: Some("cache in memory".to_string()),
                            recommended: Some(true),
                        },
                    ],
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(
            app.popup.as_ref().is_some_and(|pop| pop.help_in_popup),
            "help shows in place"
        );
        for key in [
            "j",
            "k",
            "Tab",
            "Shift-Tab",
            "1",
            "g",
            "G",
            "Ctrl-d",
            "Ctrl-u",
            "r",
        ] {
            assert_eq!(
                press(&mut app, key),
                Vec::new(),
                "{key} rests while help shows"
            );
        }
        assert_eq!(
            app.popup.as_ref().map(|pop| (pop.option_idx, pop.scroll)),
            Some((1, 0)),
            "no key moved the option or the scroll behind the help"
        );
        assert!(app.toast.is_none(), "`r` refetched nothing behind the help");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(
            app.popup.as_ref().is_some_and(|pop| !pop.help_in_popup),
            "Esc returns to the popup"
        );
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.option_idx),
            Some(0),
            "digits work again once help leaves"
        );
    }

    #[test]
    fn popup_item_left_stays_open_and_toasts_once() {
        // Home keeps updating behind the popup: when the item leaves
        // Needs you the popup says so and a toast fires once, and the
        // popup never closes itself.
        use crate::client::{ClientError, SnapshotFetch};
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(app.popup.is_some());
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(crate::model::Snapshot::default()),
                etag: None,
                read_s: 0,
            })),
        );
        assert!(app.popup.is_some(), "the popup never closes itself");
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(popup::POPUP_GONE)
        );
        let first = app.toast.clone();
        update(
            &mut app,
            Event::Fetched(Err(ClientError::Down("refused".to_string()))),
        );
        // A later fetch never re-fires the gone toast over a live one:
        // either the same gone toast or an outage toast reads, and the
        // popup still stays open.
        assert!(app.popup.is_some());
        assert!(app.toast.is_some());
        let _ = first;
    }

    #[test]
    fn popup_agent_gone_stays_open_and_toasts_once() {
        // Ticket 1775 item 1: a pure agent popup names no needs-you
        // item, so when its row leaves the snapshot the popup would
        // read as an empty titled box. It reads the unknown-agent
        // line and toasts it once instead, like the Needs-you path,
        // and never closes itself.
        use crate::client::SnapshotFetch;
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-x".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        });
        app.selected = Some("agent-x".to_string());
        app.home.focus = Pane::Agents;
        let _ = press(&mut app, "Enter");
        assert_eq!(
            app.popup
                .as_ref()
                .and_then(|pop| pop.agent_id.clone())
                .as_deref(),
            Some("agent-x"),
            "Enter opens the pure agent popup"
        );
        assert!(app.popup.as_ref().is_some_and(|pop| pop.need_id.is_none()));
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(crate::model::Snapshot {
                    agents: Some(Section::Data(Vec::new())),
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        assert!(app.popup.is_some(), "the popup never closes itself");
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(crate::words::UNKNOWN_AGENT)
        );
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(crate::model::Snapshot {
                    agents: Some(Section::Data(Vec::new())),
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        // A later fetch never re-fires the gone toast: the popup
        // still stays open with the same toast.
        assert!(app.popup.is_some());
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some(crate::words::UNKNOWN_AGENT)
        );
    }

    #[test]
    fn popup_toast_replaces_and_ages_out() {
        // A new toast replaces the old (no queue); success reads 2 s
        // and error 4 s on the 1 Hz ticker. Toasts carry the
        // acceptance shapes, not the prompt-row lines.
        use crate::clipboard::{CopyOutcome, CopyReason};
        let mut app = app_with_snapshot();
        update(
            &mut app,
            Event::CopyDone {
                url: "https://example.com/repo-a/38".to_string(),
                outcome: CopyOutcome::ViaTmux,
                seq: 1,
            },
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("copied ticket URL, 29 chars")
        );
        assert_eq!(app.toast.as_ref().map(|toast| toast.ticks_left), Some(2));
        update(
            &mut app,
            Event::CopyDone {
                url: "https://example.com/repo-a/38".to_string(),
                outcome: CopyOutcome::SentToTerminal,
                seq: 2,
            },
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("copy sent, terminal did not answer")
        );
        update(
            &mut app,
            Event::CopyDone {
                url: "https://example.com/repo-a/38".to_string(),
                outcome: CopyOutcome::Failed(CopyReason::NoRoute),
                seq: 3,
            },
        );
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.as_str()),
            Some("copy failed: no clipboard route")
        );
        assert!(app.toast.as_ref().is_some_and(|toast| toast.error));
        assert_eq!(app.toast.as_ref().map(|toast| toast.ticks_left), Some(4));
        for _ in 0..4 {
            update(&mut app, Event::Tick { now_epoch_s: 1000 });
        }
        assert!(app.toast.is_none(), "error toasts clear after 4 ticks");
    }

    #[test]
    fn popup_holds_the_one_focus_through_scroll_help_and_close() {
        // The popup is modal with one focus: `j`/`k` move the option
        // (never the Home cursor), `?` shows help in place, `Esc`
        // returns to the popup and `q` closes it with the Home focus
        // and cursor exactly where they sat.
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(app.popup.is_some());
        assert_eq!(app.home.focus, Pane::NeedsYou, "focus stays put");
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.home.need_cursor, 0, "Home never moves behind the popup");
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(
            app.popup.as_ref().is_some_and(|pop| pop.help_in_popup),
            "help shows in place"
        );
        assert_eq!(press(&mut app, "j"), Vec::new(), "keys stay modal in help");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.popup.is_some(), "Esc returns to the popup");
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert!(app.popup.is_none(), "q closes");
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(app.home.need_cursor, 0);
    }

    #[test]
    fn help_overlay_scrolls_instead_of_moving_home() {
        // `j` and `G` scroll the boxed help under its pinned legend
        // while it is open: the Home cursor and focus sit exactly
        // where they sat, and `q` closes with no residue.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.home.focus = Pane::NeedsYou;
        app.home.show_help = true;
        let cursor = app.home.need_cursor;
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.home.help_scroll, 1, "`j` scrolls one row");
        assert_eq!(press(&mut app, "Ctrl-d"), Vec::new());
        assert_eq!(app.home.help_scroll, 11, "`Ctrl-d` pages ten rows");
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.home.help_scroll, 10, "`k` scrolls back");
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(
            app.home.help_scroll > 10,
            "`G` parks at the last row, got {}",
            app.home.help_scroll
        );
        assert_eq!(
            app.home.need_cursor, cursor,
            "Home never moves behind the help"
        );
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert!(!app.home.show_help, "`q` closes the overlay");
    }

    #[test]
    fn popup_keys_come_from_the_key_table() {
        // Every popup key resolves in the table's Popup rows, so the
        // boxed `?` help and the popup bottom bar can never disagree
        // with what the keys do.
        use crate::keys::{lookup, Mode};
        for key in [
            "Enter",
            "y",
            "Y",
            "L",
            "Esc",
            "q",
            "r",
            "?",
            "Tab",
            "Shift-Tab",
            "j",
            "k",
            "Ctrl-d",
            "Ctrl-u",
            "g",
            "G",
        ] {
            assert!(
                lookup(Mode::Popup, key).is_some(),
                "no Popup row for {key:?}"
            );
        }
        assert!(
            lookup(Mode::Popup, "1-9").is_some(),
            "no Popup row for the option digits"
        );
    }

    #[test]
    fn yank_copies_the_cursor_url_and_toasts_it() {
        // `y` on Needs you emits the copy effect for the cursor
        // item's route with no notice yet; the loop folds the
        // outcome back as `CopyDone`, which toasts the acceptance
        // shape while the prompt row stays clear. Ticks clear the
        // toast, and the prompt row never names the copy.
        use crate::clipboard::CopyOutcome;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        let url = "http://127.0.0.1:8420/#/t/repo-a/38".to_string();
        assert_eq!(press(&mut app, "y"), vec![Effect::Yank(url.clone())]);
        assert_eq!(
            app.prompt_line(),
            None,
            "the flash waits for the performed copy, never a guess"
        );
        update(
            &mut app,
            Event::CopyDone {
                url: url.clone(),
                outcome: CopyOutcome::SentToTerminal,
                seq: 1,
            },
        );
        assert_eq!(app.prompt_line(), None, "the prompt row stays clear");
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some("copy sent, terminal did not answer".to_string()),
            "the toast names the send"
        );
        update(&mut app, Event::Tick { now_epoch_s: 0 });
        assert!(app.toast.is_some(), "the toast survives its first tick");
        update(&mut app, Event::Tick { now_epoch_s: 0 });
        assert_eq!(app.toast, None, "the second tick clears the toast");
    }

    #[test]
    fn copy_done_toasts_every_outcome_with_its_word() {
        // Every outcome lands on a toast in the acceptance shape:
        // the tmux copy with its char count, every send with the
        // unverified send word, every failure with its reason and
        // the err border, so no copy ever reads as silent and no
        // send ever reads as verified. The prompt row stays clear:
        // the outcome never reads twice.
        use crate::clipboard::{CopyOutcome, CopyReason};
        let mut app = app_with_snapshot();
        let url = "https://example.com/repo-a/38".to_string();
        let sent = "copy sent, terminal did not answer";
        for (outcome, message, error) in [
            (
                CopyOutcome::ViaTmux,
                "copied ticket URL, 29 chars".to_string(),
                false,
            ),
            (CopyOutcome::ViaTmuxClipboardOff, sent.to_string(), false),
            (CopyOutcome::SentToTerminal, sent.to_string(), false),
            (
                CopyOutcome::TmuxFailedSentToTerminal(CopyReason::TmuxTooOld),
                sent.to_string(),
                false,
            ),
            (
                CopyOutcome::TmuxFailedSentToTerminal(CopyReason::TmuxNoAnswer),
                sent.to_string(),
                false,
            ),
            (
                CopyOutcome::Failed(CopyReason::TmuxTooOld),
                "copy failed: tmux is too old: needs 3.2 or newer".to_string(),
                true,
            ),
            (
                CopyOutcome::Failed(CopyReason::TmuxNoAnswer),
                "copy failed: tmux did not answer".to_string(),
                true,
            ),
            (
                CopyOutcome::Failed(CopyReason::NoRoute),
                "copy failed: no clipboard route".to_string(),
                true,
            ),
            (
                CopyOutcome::Failed(CopyReason::TooLarge),
                "copy failed: over 100 KB".to_string(),
                true,
            ),
            (
                CopyOutcome::Failed(CopyReason::Unsafe),
                "copy failed: control characters".to_string(),
                true,
            ),
        ] {
            update(
                &mut app,
                Event::CopyDone {
                    url: url.clone(),
                    outcome,
                    seq: 1,
                },
            );
            assert_eq!(app.prompt_line(), None, "the prompt row stays clear");
            let toast = app.toast.as_ref().expect("a toast names the outcome");
            assert_eq!(toast.message, message, "the toast names the outcome");
            assert_eq!(toast.error, error, "only failures read err");
        }
    }

    #[test]
    fn yank_in_the_popup_copies_the_shown_url() {
        // `y` in the popup copies the shown item's ticket URL and
        // never sends: the loop reports the tmux route back, and the
        // toast names it while the prompt row stays clear.
        use crate::clipboard::CopyOutcome;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    url: Some("https://example.com/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(app.popup.is_some());
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank("https://example.com/repo-a/38".to_string())]
        );
        update(
            &mut app,
            Event::CopyDone {
                url: "https://example.com/repo-a/38".to_string(),
                outcome: CopyOutcome::ViaTmux,
                seq: 1,
            },
        );
        assert_eq!(app.prompt_line(), None, "the prompt row stays clear");
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(words::toast_copied_line("https://example.com/repo-a/38")),
            "the toast names the copy"
        );
    }

    #[test]
    fn yank_uses_the_polled_server_address() {
        // The copied URL rides on the `--addr` base the app polls:
        // a custom port lands in the yanked URL verbatim.
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.server_addr = "127.0.0.1:9999".to_string();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:9999/#/t/repo-a/38".to_string()
            )]
        );
    }

    #[test]
    fn yank_without_a_route_flashes_instead_of_copying_nothing() {
        // An item with no route yanks nothing: the prompt row says
        // so, and no effect reaches the terminal.
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("doctor".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        assert_eq!(press(&mut app, "y"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some(words::NOTHING_TO_YANK));
    }

    #[test]
    fn yank_on_agent_rows_copies_the_dashboard_url() {
        // One meaning per key: `y` names a ticket URL wherever a
        // ticket reads. On an agent row (the Home Running-now focus
        // or the full-screen agent view) the row names its ticket
        // route under the polled address; with no ticket (or no row
        // at all) the prompt row flashes instead of copying
        // nothing. Peek and Limits stay quiet: no ticket reads
        // there.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.home.focus = Pane::Agents;
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/41".to_string()
            )]
        );
        app.screen = Screen::Agent;
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/41".to_string()
            )]
        );
        app.snapshot.as_mut().unwrap().agents =
            Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-free".to_string()),
                ..Default::default()
            }]));
        app.selected = Some("agent-free".to_string());
        assert_eq!(press(&mut app, "y"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some(words::NOTHING_TO_YANK));
    }

    #[test]
    fn yank_ref_copies_the_reference_wherever_a_ticket_reads() {
        // `Y` is the reference twin of `y`: the needs-you cursor's
        // ref, or the selected agent row's ticket ref (on Home, on
        // Agents, and on the agent view). A ticketless row flashes
        // like a missing URL; Peek and Limits stay quiet. The modal
        // popup yanks its shown ref with `Y` beside the URL on `y`.
        use crate::layout::Pane;
        use crate::model::Section;
        let mut app = app_with_snapshot();
        app.snapshot = Some(crate::model::Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            agents: Some(Section::Data(vec![crate::model::AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        });
        app.home.focus = Pane::NeedsYou;
        assert_eq!(
            press(&mut app, "Y"),
            vec![Effect::Yank("repo-a#38".to_string())]
        );
        assert_eq!(
            press(&mut app, "Enter"),
            vec![Effect::FetchTimeline {
                repo: "repo-a".to_string(),
                number: 38,
            }]
        );
        assert!(
            app.popup.is_some(),
            "Enter opens the popup, not the detail view"
        );
        assert_eq!(app.screen, Screen::Home, "the popup overlays Home");
        assert_eq!(
            press(&mut app, "Y"),
            vec![Effect::Yank("repo-a#38".to_string())],
            "`Y` yanks the shown ref in the popup"
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        app.screen = Screen::Agents;
        assert_eq!(
            press(&mut app, "Y"),
            vec![Effect::Yank("repo-a#41".to_string())]
        );
        app.screen = Screen::Home;
        app.home.focus = Pane::Limits;
        assert_eq!(press(&mut app, "Y"), Vec::new());
        assert_eq!(app.prompt_line(), None);
    }

    #[test]
    fn yank_stays_quiet_away_from_a_ticket() {
        // `y` names a ticket URL: with no needs-you item addressed
        // and no agent row selected, it copies nothing. The Peek and
        // Limits panes name no ticket, so the flash stays out there
        // too.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.home.focus = Pane::Peek;
        assert_eq!(press(&mut app, "y"), Vec::new());
        assert_eq!(app.prompt_line(), None);
        app.home.focus = Pane::Limits;
        assert_eq!(press(&mut app, "y"), Vec::new());
        assert_eq!(app.prompt_line(), None);
    }

    fn limit_snapshot() -> crate::model::Snapshot {
        use crate::model::{NeedsYou, NeedsYouItem, Quota, QuotaProvider, QuotaWindow, Section};
        use std::collections::BTreeMap;
        crate::model::Snapshot {
            quota: Some(Section::Data(Quota {
                providers: BTreeMap::from([(
                    "provider-a".to_string(),
                    QuotaProvider {
                        state: Some("ok".to_string()),
                        windows: BTreeMap::from([(
                            "weekly".to_string(),
                            QuotaWindow {
                                used_pct: Some(42.0),
                            },
                        )]),
                        stale: None,
                        ..Default::default()
                    },
                )]),
            })),
            needs_you: Some(Section::Data(NeedsYou {
                items: vec![NeedsYouItem {
                    kind: Some("limit-blocked".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        }
    }

    #[test]
    fn enter_on_a_limit_item_focuses_limits_while_it_draws() {
        // A limit item names no ticket but reads its sentence in the
        // Limits pane, so Enter parks focus there through the one
        // Tab predicate.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.snapshot = Some(limit_snapshot());
        assert!(crate::home::limits_takes_focus(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            &[],
            true,
        ));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.home.focus, Pane::Limits);
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn enter_on_a_limit_item_stays_put_when_limits_draws_nothing() {
        // Below its chrome budget Limits draws nothing to park on,
        // so Enter stays on Needs you instead of parking focus
        // where no title, rule and row can show. (At 40x12 the
        // focused narrow pane keeps its one-row floor, so the
        // starved size below owns this case.)
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let mut app = app_with_snapshot();
        let mut doc = limit_snapshot();
        doc.agents = Some(Section::Data(vec![AgentRow {
            id: Some("agent-a9".to_string()),
            status: Some("running".to_string()),
            ..Default::default()
        }]));
        app.snapshot = Some(doc);
        app.home.view_width = 40;
        app.home.view_height = 8;
        assert!(!crate::home::limits_takes_focus(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            &[],
            true,
        ));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.home.focus, Pane::NeedsYou);
    }

    #[test]
    fn enter_opens_the_popup_then_the_agent_view_and_a_miss_keeps_the_screen() {
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        // Enter on the Needs-you pane opens nothing with no items;
        // Enter on Running now opens the popup (one peek fetch).
        update(
            &mut app,
            Event::Key {
                key: "Enter".into(),
            },
        );
        assert_eq!(app.screen, Screen::Home);
        assert!(app.popup.is_none());
        app.home.focus = Pane::Agents;
        update(
            &mut app,
            Event::Key {
                key: "Enter".into(),
            },
        );
        assert!(
            app.popup.is_some(),
            "Enter on Running now opens the popup first"
        );
        // Enter inside the popup opens the full agent view.
        update(
            &mut app,
            Event::Key {
                key: "Enter".into(),
            },
        );
        assert_eq!(
            app.screen,
            Screen::Agent,
            "Enter in the popup opens the agent view"
        );
        assert!(app.peek.open, "the agent view opens the pane with it");
        update(
            &mut app,
            Event::Fetched(Err(crate::client::ClientError::Down("refused".to_string()))),
        );
        assert!(app.snapshot.is_some());
        assert_eq!(app.missed, 1);
    }

    #[test]
    fn the_agents_screen_opens_sorts_yanks_and_returns() {
        // `a` opens the table from Home and does nothing on it;
        // `:agents` does the same. `s` cycles the sort and `S`
        // reverses it, `y` yanks the ticket URL and `Y` the ticket
        // reference (one meaning per key, as on Home), `za` folds
        // the ended rows, `Enter` opens the popup for the row (and
        // `Enter` inside the agent view), and `q` (and `Esc`) go
        // back Home, never quitting.
        use crate::agents_view::SortKey;
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.home.focus = Pane::Agents;
        assert_eq!(app.screen, Screen::Home);
        assert_eq!(press(&mut app, "a"), Vec::new());
        assert_eq!(app.screen, Screen::Agents, "`a` opens the table");
        assert_eq!(press(&mut app, "a"), Vec::new());
        assert_eq!(app.screen, Screen::Agents, "`a` does nothing on Agents");
        assert_eq!(app.agents.sort, SortKey::Running);
        assert_eq!(press(&mut app, "s"), Vec::new());
        assert_eq!(app.agents.sort, SortKey::Ticket, "`s` cycles the sort");
        assert_eq!(press(&mut app, "S"), Vec::new());
        assert!(app.agents.reverse, "`S` reverses the sort");
        assert_eq!(press(&mut app, "S"), Vec::new());
        assert!(!app.agents.reverse, "`S` again restores the direction");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.screen, Screen::Home, "Esc goes back Home");
        assert!(!app.quit, "Esc never quits");
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["a", "g", "e", "n", "t", "s"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agents, "`:agents` opens the table");
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(
            app.peek.following,
            "`p` pins the peek follow to the selection"
        );
        assert!(
            app.peek.open,
            "`p` opens the peek below the table, where the pin draws"
        );
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(!app.peek.open, "`p` again closes the peek");
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/41".to_string()
            )],
            "`y` yanks the ticket URL under the polled address"
        );
        assert_eq!(
            press(&mut app, "Y"),
            vec![Effect::Yank("repo-a#41".to_string())],
            "`Y` yanks the ticket reference"
        );
        assert_eq!(
            press(&mut app, "Enter"),
            vec![
                Effect::FetchPeek {
                    id: "agent-a9".to_string(),
                    repo: "repo-a".to_string(),
                    number: 41,
                    role: Some("worker".to_string()),
                },
                Effect::FetchTimeline {
                    repo: "repo-a".to_string(),
                    number: 41,
                },
            ],
            "Enter opens the popup for the row"
        );
        assert!(app.popup.is_some(), "Enter opens the popup first");
        assert_eq!(app.screen, Screen::Agents, "the popup overlays Agents");
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.screen,
            Screen::Agent,
            "Enter inside opens the agent view"
        );
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            app.screen,
            Screen::Agents,
            "Esc in the agent view returns to Agents"
        );
        assert_eq!(
            press(&mut app, "Enter"),
            vec![
                Effect::FetchPeek {
                    id: "agent-a9".to_string(),
                    repo: "repo-a".to_string(),
                    number: 41,
                    role: Some("worker".to_string()),
                },
                Effect::FetchTimeline {
                    repo: "repo-a".to_string(),
                    number: 41,
                },
            ],
            "Enter opens the popup again"
        );
        assert!(app.popup.is_some());
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agent);
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert_eq!(
            app.screen,
            Screen::Agents,
            "`q` in the agent view backs out to Agents too"
        );
        assert!(!app.quit, "`q` never quits from the agent view");
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert_eq!(app.screen, Screen::Home, "`q` goes back Home");
        assert!(!app.quit, "`q` never quits from Agents");
        assert_eq!(press(&mut app, "a"), Vec::new());
        assert_eq!(press(&mut app, "/"), Vec::new());
        for key in ["w", "o", "r", "k", "e", "r"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(app.prompt_line().as_deref(), Some("/worker (1/1)"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(
            app.screen,
            Screen::Home,
            "Esc with a kept query still goes Home"
        );
    }

    fn app_with_now(now: f64) -> App {
        use crate::model::FleetHeader;
        let mut app = app_with_snapshot();
        app.snapshot.as_mut().unwrap().fleet_header = Some(FleetHeader {
            now: Some(now),
            host: Some("host-1".to_string()),
            ..Default::default()
        });
        app
    }

    #[test]
    fn tick_keeps_data_and_never_blanks() {
        let mut app = app_with_now(1000.0);
        update(&mut app, Event::Tick { now_epoch_s: 1012 });
        assert!(app.snapshot.is_some());
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 12,
                read_s: None
            })
        );
    }

    #[test]
    fn a_failed_poll_sets_down_and_a_good_poll_clears_it() {
        // The core contract behind the Home header: the first
        // failed poll keeps the last good snapshot and names the
        // outage; the first success clears it with no residue.
        use crate::client::{ClientError, SnapshotFetch};
        let mut app = app_with_now(1000.0);
        update(&mut app, Event::Tick { now_epoch_s: 1040 });
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 40,
                read_s: None
            })
        );
        app.note_fetch(Err(ClientError::Down("refused".to_string())));
        assert_eq!(
            app.footer,
            Some(Footer::Down {
                age_s: 40,
                addr: None
            })
        );
        assert_eq!(app.missed, 1);
        assert!(
            app.snapshot.as_ref().is_some_and(|doc| doc
                .fleet_header
                .as_ref()
                .is_some_and(|header| header.host.as_deref() == Some("host-1"))),
            "a failed poll keeps the last good data"
        );
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
        assert_eq!(app.missed, 0);
        assert!(
            app.snapshot
                .as_ref()
                .is_some_and(|doc| doc.fleet_header.is_none()),
            "a good poll replaces the snapshot, keeping no residue"
        );
    }

    #[test]
    fn a_failed_first_direct_read_is_cold_and_a_live_one_replaces_it() {
        // A failed first direct read names the failure with the
        // retry countdown; the first live answer replaces it with
        // the live footer.
        use crate::client::{ClientError, SnapshotFetch};
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.poll_s = 5;
        app.footer = Some(Footer::Waiting {
            addr: crate::constants::DEFAULT_ADDR.to_string(),
        });
        app.note_fetch(Err(ClientError::Direct(
            "korapy not found on PATH".to_string(),
        )));
        assert!(app.snapshot.is_none(), "no rows before the first read");
        assert!(
            matches!(app.footer, Some(Footer::DirectError { .. })),
            "a failed first read names the failure, got {:?}",
            app.footer
        );
        assert_eq!(app.retry_in_s, 5, "the first miss names one interval");
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
    }

    #[test]
    fn yank_still_copies_on_a_direct_failure_screen() {
        // `y` works while the screen shows a failed direct read:
        // the failure sentence must not swallow it.
        use crate::model::Section;
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.snapshot = Some(Snapshot {
            needs_you: Some(Section::Data(crate::model::NeedsYou {
                items: vec![crate::model::NeedsYouItem {
                    kind: Some("decision".to_string()),
                    ref_: Some("repo-a#38".to_string()),
                    link: Some("#/t/repo-a/38".to_string()),
                    ..Default::default()
                }],
                ..Default::default()
            })),
            ..Default::default()
        });
        app.footer = Some(Footer::DirectError {
            detail: "exit 3: nothing to report".to_string(),
            age_s: 40,
        });
        assert_eq!(
            press(&mut app, "y"),
            vec![Effect::Yank(
                "http://127.0.0.1:8420/#/t/repo-a/38".to_string()
            )],
            "`y` copies on a failure screen exactly like on a live one"
        );
    }

    #[test]
    fn a_direct_refusal_masks_a_pasted_credential() {
        // The refusal sentence and the popup toast share one
        // builder: a provider credential in the failure detail
        // masks to the marker there exactly like on the title and
        // footer lines. The token stays built, never literal.
        let leaked = [["gh", "p_"].join(""), "abcDEF1234567890".to_string()].join("");
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.footer = Some(Footer::DirectError {
            detail: format!("exit 3: {leaked}"),
            age_s: 40,
        });
        let (_, sentence) = refusal_for(&app).expect("a failed direct read refuses answers");
        assert!(
            sentence.contains("[redacted]") && !sentence.contains("abcDEF1234567890"),
            "the refusal masks the credential, got {sentence:?}"
        );
    }

    #[test]
    fn a_failed_direct_poll_keeps_the_api_refusal_footer() {
        // The refusal names the API-fed panes, not the fleet: one
        // transient direct failure must not replace it with the
        // direct-error sentence. The miss streak still advances so
        // the retry countdown re-arms.
        use crate::client::{ClientError, SnapshotFetch};
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.poll_s = 5;
        app.snapshot = Some(Snapshot::default());
        app.footer = Some(Footer::ApiMismatch {
            line: "API v99 refused.".to_string(),
        });
        app.note_fetch(Err(ClientError::Direct(
            "korapy not found on PATH".to_string(),
        )));
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "the refusal survives a failed direct poll, got {:?}",
            app.footer
        );
        assert_eq!(app.missed, 1, "the miss streak still advances");
        assert!(
            app.snapshot.is_some(),
            "a failed poll keeps the last good data"
        );
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "a good direct poll keeps the refusal too, got {:?}",
            app.footer
        );
    }

    #[test]
    fn the_startup_event_folds_both_answers_in_poll_order() {
        // The probe's one event carries the version check and the
        // first direct read: the live answer lands in a single fold,
        // with no intermediate frame between them.
        use crate::client::{ClientError, SnapshotFetch};
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.poll_s = 5;
        let live = SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        };
        update(
            &mut app,
            Event::Started {
                version: Some(VersionDoc {
                    api: crate::constants::BUILT_API_VERSION,
                    schema_version: crate::constants::BUILT_SCHEMA_VERSION,
                }),
                fetch: Some(Ok(live)),
            },
        );
        assert!(
            matches!(app.footer, Some(Footer::Ok { .. })),
            "the startup answers land the live footer, got {:?}",
            app.footer
        );
        // A refused major arrives the same way but never blocks the
        // direct read: the fleet lands while the footer refuses the
        // API-fed panes.
        let mut refused = App::default();
        refused.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        update(
            &mut refused,
            Event::Started {
                version: Some(VersionDoc {
                    api: crate::constants::BUILT_API_VERSION + 1,
                    schema_version: crate::constants::BUILT_SCHEMA_VERSION,
                }),
                fetch: Some(Ok(SnapshotFetch::Fresh {
                    snapshot: Box::new(Snapshot::default()),
                    etag: None,
                    read_s: 0,
                })),
            },
        );
        assert!(
            refused.snapshot.is_some(),
            "a refusal never drops directly-read fleet data"
        );
        assert!(
            matches!(refused.footer, Some(Footer::ApiMismatch { .. })),
            "a refusal lands the refusal footer, got {:?}",
            refused.footer
        );
        // A down server keeps waiting through the version half and
        // lands the cold down state on the snapshot half.
        let mut down = App::default();
        down.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        down.poll_s = 5;
        down.footer = Some(Footer::Waiting {
            addr: down.server_addr.clone(),
        });
        update(
            &mut down,
            Event::Started {
                version: None,
                fetch: Some(Err(ClientError::Down("refused".to_string()))),
            },
        );
        assert!(
            matches!(down.footer, Some(Footer::Down { .. })),
            "a down startup lands the outage footer, got {:?}",
            down.footer
        );
    }

    #[test]
    fn a_slow_poll_says_slow_not_unreachable() {
        // A read timeout means the server answered TCP: the footer
        // names the elapsed time beside the last-good age, never
        // the cannot-reach sentence.
        use crate::client::{ClientError, SnapshotFetch};
        let mut app = app_with_now(1000.0);
        update(&mut app, Event::Tick { now_epoch_s: 1040 });
        app.note_fetch(Err(ClientError::Slow {
            elapsed_s: 6,
            detail: "timed out".to_string(),
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Slow {
                age_s: 40,
                addr: None,
                elapsed_s: 6,
            })
        );
        assert_eq!(app.missed, 1);
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
    }

    #[test]
    fn a_bad_snapshot_poll_names_the_answer_and_its_reason() {
        // A 200 with a body the client cannot decode is not an
        // unreachable server: the footer names the
        // answered-but-unreadable sentence with the reason beside
        // the last-good age, never the cannot-reach sentence.
        use crate::client::ClientError;
        let mut app = app_with_now(1000.0);
        update(&mut app, Event::Tick { now_epoch_s: 1040 });
        app.note_fetch(Err(ClientError::BadSnapshot("expected value".to_string())));
        assert_eq!(
            app.footer,
            Some(Footer::BadSnapshot {
                age_s: 40,
                addr: None,
                detail: "expected value".to_string(),
            })
        );
        let line = crate::render::footer_line(&app);
        assert!(
            line.contains("The server answered, but the TUI could not read its answer"),
            "the footer names the unreadable answer, got {line:?}"
        );
        assert!(
            line.contains("expected value") && line.contains("40s"),
            "the footer names the reason and the age, got {line:?}"
        );
        assert!(
            !line.contains("Cannot reach") && !line.contains("unreachable"),
            "unreadable data never reads as unreachable, got {line:?}"
        );
        let (_, sentence) = refusal_for(&app).expect("unreadable data refuses answers");
        assert!(
            sentence.contains("expected value"),
            "the refusal names the reason, got {sentence:?}"
        );
        assert!(
            !sentence.contains("server down") && !sentence.contains("unreachable"),
            "the refusal never reads as unreachable, got {sentence:?}"
        );
    }

    #[test]
    fn a_bad_snapshot_before_the_first_read_names_the_address() {
        use crate::client::ClientError;
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.footer = Some(Footer::Waiting {
            addr: app.server_addr.clone(),
        });
        app.note_fetch(Err(ClientError::BadSnapshot("expected value".to_string())));
        assert_eq!(
            app.footer,
            Some(Footer::BadSnapshot {
                age_s: 0,
                addr: Some(crate::constants::DEFAULT_ADDR.to_string()),
                detail: "expected value".to_string(),
            })
        );
        let line = crate::render::footer_line(&app);
        assert!(
            line.contains("The server answered, but the TUI could not read its answer"),
            "the cold line names the unreadable answer, got {line:?}"
        );
        assert!(
            line.contains("expected value")
                && line.contains(&crate::constants::DEFAULT_ADDR.to_string()),
            "the cold line names the reason and the tried address, got {line:?}"
        );
        assert!(
            !line.contains("Cannot reach") && !line.contains("unreachable"),
            "unreadable data never reads as unreachable, got {line:?}"
        );
    }

    #[test]
    fn a_slow_poll_before_the_first_read_names_the_address() {
        use crate::client::ClientError;
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.footer = Some(Footer::Waiting {
            addr: app.server_addr.clone(),
        });
        app.note_fetch(Err(ClientError::Slow {
            elapsed_s: 6,
            detail: "timed out".to_string(),
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Slow {
                age_s: 0,
                addr: Some(crate::constants::DEFAULT_ADDR.to_string()),
                elapsed_s: 6,
            })
        );
    }

    #[test]
    fn a_warming_server_keeps_waiting_instead_of_reading_down() {
        use crate::client::ClientError;
        let mut app = App::default();
        app.server_addr = crate::constants::DEFAULT_ADDR.to_string();
        app.footer = Some(Footer::Waiting {
            addr: app.server_addr.clone(),
        });
        app.note_fetch(Err(ClientError::Warming));
        assert_eq!(
            app.footer,
            Some(Footer::Waiting {
                addr: crate::constants::DEFAULT_ADDR.to_string(),
            })
        );
        assert_eq!(app.missed, 0);
    }

    #[test]
    fn a_slow_read_over_two_seconds_rides_the_ok_footer() {
        use crate::client::SnapshotFetch;
        let mut app = app_with_snapshot();
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 3,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: Some(3),
            })
        );
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
    }

    #[test]
    fn the_down_footer_keeps_counting_while_data_ages() {
        // Data 40 s ago reads 40 s ago, and the down age keeps
        // counting across ticks: the age always derives from the
        // snapshot's own `now`, never from the tick itself.
        let mut app = app_with_now(1000.0);
        update(&mut app, Event::Tick { now_epoch_s: 1040 });
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 40,
                read_s: None
            })
        );
        app.note_fetch(Err(crate::client::ClientError::Down("refused".to_string())));
        assert_eq!(
            app.footer,
            Some(Footer::Down {
                age_s: 40,
                addr: None
            })
        );
        update(&mut app, Event::Tick { now_epoch_s: 1050 });
        assert_eq!(
            app.footer,
            Some(Footer::Down {
                age_s: 50,
                addr: None
            })
        );
        assert!(app.snapshot.is_some(), "a tick never blanks the panes");
    }

    #[test]
    fn the_version_compare_names_every_outcome() {
        use crate::model::VersionDoc;
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION,
            }),
            VersionCheck::Current
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION + 1,
                schema_version: BUILT_SCHEMA_VERSION,
            }),
            VersionCheck::ApiMismatch {
                server_api: BUILT_API_VERSION + 1,
            }
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION + 1,
            }),
            VersionCheck::SchemaNewer {
                server_schema: BUILT_SCHEMA_VERSION + 1,
            }
        );
        assert_eq!(
            check_version(&VersionDoc {
                api: BUILT_API_VERSION,
                schema_version: BUILT_SCHEMA_VERSION - 1,
            }),
            VersionCheck::SchemaOlder {
                server_schema: BUILT_SCHEMA_VERSION - 1,
            }
        );
    }

    #[test]
    fn a_version_mismatch_sets_the_warning_or_refusal_footer() {
        use crate::model::VersionDoc;
        let mut current = App::default();
        current.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(current.footer, None);
        let mut newer = App::default();
        newer.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        assert!(matches!(newer.footer, Some(Footer::SchemaWarning { .. })));
        let mut older = App::default();
        older.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION - 1,
        });
        assert!(matches!(older.footer, Some(Footer::SchemaWarning { .. })));
        let mut refused = App::default();
        refused.note_version(&VersionDoc {
            api: BUILT_API_VERSION + 1,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert!(matches!(refused.footer, Some(Footer::ApiMismatch { .. })));
    }

    #[test]
    fn q_closes_the_help_overlay_before_quitting() {
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(app.home.show_help);
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert!(!app.home.show_help, "`?` then `q` closes the overlay");
        assert!(!app.quit, "closing the overlay never quits");
        assert_eq!(
            press(&mut app, "q"),
            vec![Effect::Quit(0)],
            "the next `q` quits on Home"
        );
        assert!(app.quit);
    }

    #[test]
    fn r_emits_a_fetch_effect_and_performs_no_io() {
        // Refetch is an effect for the fetch worker: the pure
        // transition returns it without touching the snapshot, and
        // the main loop never polls on the UI thread for it.
        let mut app = app_with_snapshot();
        app.snapshot = None;
        assert_eq!(press(&mut app, "r"), vec![Effect::FetchSnapshot]);
        assert!(app.snapshot.is_none(), "update performs no IO");
        assert_eq!(app.missed, 0);
    }

    #[test]
    fn keys_dispatch_through_the_one_table() {
        use crate::keys::{lookup, Action, Mode};
        assert_eq!(lookup(Mode::Home, "q"), Some(Action::BackOrQuit));
        assert_eq!(lookup(Mode::Home, "Ctrl-C"), Some(Action::QuitNow));
        assert_eq!(lookup(Mode::Home, "r"), Some(Action::Refetch));
        let mut app = app_with_snapshot();
        assert_eq!(update(&mut app, Event::Key { key: "j".into() }), Vec::new());
        assert!(!app.quit);
        assert_eq!(app.screen, Screen::Home);
    }

    fn press(app: &mut App, key: &str) -> Vec<Effect> {
        update(
            app,
            Event::Key {
                key: key.to_string(),
            },
        )
    }

    fn app_with_agents() -> App {
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let rows = ["agent-a1", "agent-a2", "agent-a3"]
            .iter()
            .map(|id| AgentRow {
                id: Some(id.to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(rows)),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-a1".to_string()),
            ..Default::default()
        };
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        app
    }

    #[test]
    fn a_count_turns_a_step_motion_into_a_counted_one() {
        // `5j` parks the count, then resolves through the key table
        // as one counted motion: the 5 rides along into the Home
        // slot instead of evaporating, clamped to the last row.
        let mut app = app_with_agents();
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(app.keys.count, Some(5));
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.keys.count, None, "the count clears once used");
        assert_eq!(app.keys.prefix, None);
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-a3"),
            "the count reaches the motion"
        );
        assert!(!app.quit);
    }

    #[test]
    fn a_count_carries_its_direction() {
        // `5k` from the last row moves up five, clamped to the first
        // row: counts keep the direction of their motion.
        let mut app = app_with_agents();
        app.selected = Some("agent-a3".to_string());
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a1"));
        assert!(!app.quit);
    }

    #[test]
    fn a_count_clears_on_every_dispatched_action() {
        // Section 3 allows counts on `j`/`k` only: `5G` jumps to the
        // last row and spends the count doing it, so a later `j`
        // moves one row instead of five.
        let mut app = app_with_agents();
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert_eq!(app.keys.count, None, "a non-step action clears the count");
        assert_eq!(app.selected.as_deref(), Some("agent-a3"));
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-a2"),
            "`5G` then `k` moves one row, not five"
        );
        assert!(!app.quit);
    }

    fn snapshot_with_agent(id: &str, repo: &str, number: u64, role: &str) -> Snapshot {
        use crate::model::{AgentRow, Section};
        Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some(id.to_string()),
                repo: Some(repo.to_string()),
                number: Some(number),
                role: Some(role.to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        }
    }

    fn peek_target() -> PeekTarget {
        PeekTarget {
            id: "agent-a9".to_string(),
            repo: "repo-a".to_string(),
            number: 41,
            role: Some("worker".to_string()),
        }
    }

    #[test]
    fn selected_parts_carries_the_row_role() {
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        assert_eq!(
            app.selected_parts(),
            Some(("repo-a".to_string(), 41, Some("worker".to_string())))
        );
    }

    #[test]
    fn selected_parts_addresses_nothing_without_a_ticket() {
        // `Snapshot::default` carries no agent rows: no target, zero
        // calls.
        assert_eq!(app_with_snapshot().selected_parts(), None);
        let mut paused = app_with_snapshot();
        paused.peek.following = false;
        assert_eq!(paused.selected_parts(), None);
    }

    #[test]
    fn g_re_pins_peek_to_the_selection() {
        let mut app = app_with_snapshot();
        app.peek.following = false;
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(app.peek.following, "`G` follows again");
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(app.peek.following, "re-following is idempotent");
    }

    #[test]
    fn movement_keys_scroll_the_peek_pane_while_it_holds_focus() {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: vec![
                PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: "x".to_string(),
                    head: false,
                },
                PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: "y".to_string(),
                    head: false,
                },
            ],
            truncated: false,
        });
        app.home.focus = Pane::Peek;
        assert_eq!(press(&mut app, "j"), Vec::new());
        // Only the peek branch advances the scroll: the Home motion
        // arm is a no-op under peek focus, so a scroll of 1 proves
        // the motion never reached the list.
        assert_eq!(app.peek.scroll, 1);
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.peek.scroll, 0);
    }

    #[test]
    fn a_count_rides_into_the_peek_scroll() {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..20)
                .map(|i| PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: format!("line {i}"),
                    head: false,
                })
                .collect(),
            truncated: false,
        });
        app.home.focus = Pane::Peek;
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.peek.scroll, 5, "`5j` scrolls five rows");
        assert_eq!(press(&mut app, "G"), Vec::new());
        // Twenty entries read thirty-nine laid-out rows with their
        // rules; `G` parks on the last full window of them.
        let body_len = peek_body_len(&app);
        assert_eq!(body_len, 39, "twenty entries read thirty-nine rows");
        assert_eq!(
            app.peek.scroll,
            body_len.saturating_sub(peek_visible_body(&app).max(1)),
            "`G` is the bottom row"
        );
        assert!(app.peek.following, "`G` follows again while scrolling");
    }

    #[test]
    fn g_from_another_focus_parks_a_tail_request() {
        // `G` reaches the tail from any focus: away from Peek it
        // still parks the tail request and moves the shown pane at
        // once, so a retarget fetch landing after it reaches the new
        // tail on its first `G`, not the second.
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..20)
                .map(|i| PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: format!("line {i}"),
                    head: false,
                })
                .collect(),
            truncated: false,
        });
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(
            app.peek.want_tail,
            "`G` parks a tail request away from Peek"
        );
        // Twenty entries read thirty-nine laid-out rows with their
        // rules; `G` parks on the last full window of them.
        let body_len = crate::peek::body_for(
            &app.peek,
            app.snapshot.as_ref(),
            app.home.view_width.max(1),
            app.ascii,
        )
        .len();
        assert_eq!(body_len, 39, "twenty entries read thirty-nine rows");
        assert_eq!(
            app.peek.scroll,
            body_len.saturating_sub(peek_visible_body(&app).max(1)),
            "`G` shows the tail at once"
        );
        assert!(app.peek.following, "`G` follows again away from Peek");
    }

    /// Sixty one-line entries plus one multi-row tool result as the
    /// newest, then the refresh that collapses it to head plus count
    /// and appends arrivals: the serve shape of a real stream, long
    /// enough that the Home peek at 120x40 windows into it.
    fn collapse_pair(arrivals: usize) -> (crate::model::PeekDoc, crate::model::PeekDoc) {
        use crate::model::{PeekDoc, PeekLine};
        let says = |at: String, n: usize| PeekLine {
            at,
            kind: String::new(),
            text: format!("entry {n}"),
            head: true,
        };
        let elbows = |at: String, text: String, head: bool| PeekLine {
            at,
            kind: "bash".to_string(),
            text,
            head,
        };
        let mut old_lines: Vec<PeekLine> = (0..60)
            .map(|n| says(format!("19:{:02}:{:02}", 40 + n / 60, n % 60), n))
            .collect();
        old_lines.push(elbows(
            "19:41:00".to_string(),
            "make check 2>&1 | tail -25".to_string(),
            true,
        ));
        for n in 0..8 {
            old_lines.push(elbows(
                "19:41:00".to_string(),
                format!("check output line {n}"),
                false,
            ));
        }
        let mut new_lines: Vec<PeekLine> = (0..60)
            .map(|n| says(format!("19:{:02}:{:02}", 40 + n / 60, n % 60), n))
            .collect();
        new_lines.push(elbows(
            "19:41:00".to_string(),
            "make check 2>&1 | tail -25".to_string(),
            true,
        ));
        new_lines.push(elbows(
            "19:41:00".to_string(),
            "+8 lines".to_string(),
            false,
        ));
        for n in 0..arrivals {
            new_lines.push(says(format!("19:42:{n:02}"), 60 + n));
        }
        let doc = |lines| PeekDoc {
            state: "ready".to_string(),
            lines,
            truncated: false,
        };
        (doc(old_lines), doc(new_lines))
    }

    /// A running agent under an open Home peek pane at 120x40 with
    /// the pane's target shown: the rig the paused-peek interaction
    /// tests drive through the production key dispatch.
    fn paused_peek_app(old: crate::model::PeekDoc) -> App {
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.home.view_width = 120;
        app.home.view_height = 40;
        app.home.focus = Pane::Peek;
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.open = true;
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(old);
        app
    }

    /// The drawn Home peek body row texts at 120x40, in order.
    fn home_peek_texts(app: &App) -> Vec<String> {
        use crate::home::{LineRole, TableTag};
        let peek_width = 120usize.saturating_sub(crate::home::PEEK_BOX_CHROME);
        let peek =
            crate::peek::render_full_rows(&app.peek, app.snapshot.as_ref(), peek_width, app.ascii);
        let head =
            crate::peek::newest_head(&app.peek, app.snapshot.as_ref(), peek_width, app.ascii);
        let frame = crate::home::home_frame_with_scroll(
            &app.home,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            app.ascii,
            &peek,
            head,
            app.peek.scroll,
            app.peek.following,
            "",
            app.coloured(),
        );
        frame
            .body
            .iter()
            .flat_map(|line| line.halves.iter())
            .filter(|half| {
                matches!(half.table, TableTag::Peek) && matches!(half.role, LineRole::Row)
            })
            .map(|half| half.text.clone())
            .collect()
    }

    /// The first drawn peek row carrying a time and a kind: the
    /// first visible head, never a continuation line. The box edges
    /// ride along in the row text, so the match reads past them.
    fn first_peek_head(app: &App) -> Option<String> {
        first_head_in(home_peek_texts(app))
    }

    /// The first row carrying a time and a kind among drawn peek
    /// texts: the first visible head on any surface, never a
    /// continuation line. Box edges ride along in Home texts, so the
    /// match reads past them.
    fn first_head_in(texts: Vec<String>) -> Option<String> {
        texts.into_iter().find(|text| {
            let content = text.trim_start_matches(['\u{2502}', '|', ' ']);
            content.get(2..3) == Some(":") && content.get(5..6) == Some(":")
        })
    }

    /// The Agents screen peek body row texts at 120x40, in order: the
    /// real table frame, so the taller pane windows like the screen
    /// does. The peek title opens the section and the hint closes the
    /// frame, so the body reads between them.
    fn agents_peek_texts(app: &App) -> Vec<String> {
        let frame = crate::agents_view::agents_frame(
            crate::agents_view::SortKey::Running,
            false,
            true,
            app.snapshot.as_ref(),
            app.selected.as_deref(),
            3,
            crate::render::Outage::Live { read_s: None },
            120,
            40,
            1,
            app.ascii,
            false,
            String::new(),
            "",
            &app.peek,
        );
        let title = frame.lines.iter().position(|line| line.contains("Peek: "));
        match title {
            Some(at) => frame.lines[at + 1..frame.lines.len().saturating_sub(1)].to_vec(),
            None => Vec::new(),
        }
    }

    /// The popup Peek tab body row texts in draw order: the exact
    /// content builder the popup draws (box inner width, unfolded),
    /// from its top, like `pop.scroll = 0` shows.
    fn popup_peek_texts(app: &App) -> Vec<String> {
        let wrap_w = crate::popup::popup_width(120).saturating_sub(2).max(1);
        crate::peek::render_following_rows(
            &app.peek,
            app.snapshot.as_ref(),
            wrap_w,
            app.ascii,
            false,
            false,
        )
        .into_iter()
        .map(|row| crate::peek::row_text(&row))
        .collect()
    }

    #[test]
    fn g_then_one_k_then_arrival_holds_the_first_visible_head() {
        // `G`, then ONE `k`, then one multi-row arrival that
        // collapses the previous newest entry. The raw offset names
        // a row the frame never drew (the single row below pins the
        // tail shut, and the box skips the separator the window
        // opened on), so the refresh must anchor the drawn entry:
        // the first visible head never moves.
        let (old, new) = collapse_pair(1);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(app.peek.following, "`G` follows the tail");
        let parked = app.peek.scroll;
        assert!(parked > 0, "the tail window sits below the top");
        assert!(app.peek.drawn.is_some(), "`G` re-sticks the drawn anchor");
        assert!(
            !home_peek_texts(&app)[0].contains("entry 0"),
            "the window scrolled past the oldest entry"
        );
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert!(!app.peek.following, "`k` pauses");
        assert_eq!(app.peek.scroll, parked - 1, "one `k` moves one row");
        assert!(app.peek.drawn.is_some(), "`k` re-sticks the drawn anchor");
        let head0 = first_peek_head(&app).expect("a head on screen");
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert_eq!(app.peek.fresh, 1, "the one arrival marks new");
        assert!(app.peek.drawn.is_some(), "the refresh rebuilds the anchor");
        let head1 = first_peek_head(&app).expect("a head on screen");
        assert_eq!(head0, head1, "the held entry stays under the cursor");
        // The arrival waits two rows below the held window (its rule
        // and its head): a paused pane never jumps to the tail.
        // Following again lands on the arrival; reaching the tail
        // spends its mark, like every scroll.
        assert_eq!(press(&mut app, "G"), Vec::new());
        let texts = home_peek_texts(&app);
        assert!(
            texts.last().is_some_and(|last| last.contains("entry 60")),
            "the newest entry shows, got {texts:?}"
        );
    }

    fn following_arrivals_track_the_tail(arrivals: usize) {
        // `G`, then arrivals in one refresh while following: the pane
        // tracks the tail, so the newest entry is visible, nothing
        // hides below, and the title still reads following.
        let (old, new) = collapse_pair(arrivals);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(app.peek.following, "`G` follows the tail");
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert!(app.peek.following, "the refresh keeps following the tail");
        assert_eq!(
            app.peek.scroll,
            crate::popup::TAIL_SCROLL,
            "a following refresh parks the tail offset"
        );
        assert!(
            app.peek.drawn.is_none(),
            "a following refresh drops the anchor"
        );
        assert_eq!(app.peek.fresh, arrivals, "the arrivals mark new");
        let newest = format!("entry {}", 60 + arrivals - 1);
        let texts = home_peek_texts(&app);
        assert!(
            texts.iter().any(|text| text.contains(&newest)),
            "the newest entry shows, got {texts:?}"
        );
        assert!(
            texts.last().is_some_and(|last| last.contains(&newest)),
            "nothing hides below the newest entry, got {texts:?}"
        );
        let peek_width = 120usize.saturating_sub(crate::home::PEEK_BOX_CHROME);
        let rows =
            crate::peek::render_full_rows(&app.peek, app.snapshot.as_ref(), peek_width, app.ascii);
        let title = crate::peek::row_text(&rows[0]);
        assert!(
            title.contains("following"),
            "the title reads following, got {title:?}"
        );
        assert!(
            !title.contains("scrolled"),
            "a following pane never reads scrolled, got {title:?}"
        );
    }

    #[test]
    fn one_arrival_while_following_tracks_the_tail() {
        following_arrivals_track_the_tail(1);
    }

    #[test]
    fn two_arrivals_while_following_track_the_tail() {
        following_arrivals_track_the_tail(2);
    }

    #[test]
    fn three_arrivals_while_following_track_the_tail() {
        following_arrivals_track_the_tail(3);
    }

    #[test]
    fn two_arrivals_paused_at_the_tail_hold_the_first_visible_head() {
        // The same window paused at the tail (`G`, one `k` back up,
        // one `j` back down) with two arrivals in one refresh: the
        // drawn anchor holds the entry under the cursor.
        let (old, new) = collapse_pair(2);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        let parked = app.peek.scroll;
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert!(!app.peek.following, "`k` pauses");
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.peek.scroll, parked, "`j` climbs back to the tail");
        assert!(
            app.peek.drawn.is_some(),
            "the tail window re-sticks the drawn anchor"
        );
        let head0 = first_peek_head(&app).expect("a head on screen");
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert_eq!(app.peek.fresh, 2, "both arrivals mark new");
        let head1 = first_peek_head(&app).expect("a head on screen");
        assert_eq!(head0, head1, "the held entry stays under the cursor");
    }

    #[test]
    fn k_at_the_oldest_entry_holds_the_top_across_an_arrival() {
        // `G`, then `gg` to the oldest entry, then one `k` that has
        // nowhere to climb: the offset stays at the top and the
        // arrival keeps the first entry under the cursor.
        let (old, new) = collapse_pair(1);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(app.peek.scroll, 0, "`gg` reaches the oldest entry");
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.peek.scroll, 0, "a climb at the top stays put");
        let head0 = first_peek_head(&app).expect("a head on screen");
        assert!(
            head0.contains("entry 0"),
            "the oldest entry shows, got {head0:?}"
        );
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert_eq!(app.peek.scroll, 0, "the top holds across the arrival");
        let head1 = first_peek_head(&app).expect("a head on screen");
        assert_eq!(head0, head1, "the oldest entry stays under the cursor");
    }

    #[test]
    fn paused_near_the_tail_holds_on_the_agents_screen_across_two_arrivals() {
        // Home `G`, ONE `k`, then the Agents screen at 120x40 with two
        // arrivals in one refresh. The Agents peek pane is taller than
        // Home's, so clamping the Home-held offset into its own tail
        // slid the reader off the held entry while the title still
        // read paused. The paused window starts at the held entry
        // instead: the first visible head never moves, the title keeps
        // its held word, and both arrivals mark `new`.
        let (old, new) = collapse_pair(2);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert!(!app.peek.following, "`k` pauses");
        app.screen = Screen::Agents;
        let head0 = first_head_in(agents_peek_texts(&app)).expect("a head on screen");
        assert!(
            !head0.contains("entry 0"),
            "one `k` off the tail never shows the oldest entry, got {head0:?}"
        );
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert_eq!(app.peek.fresh, 2, "both arrivals mark new");
        let texts = agents_peek_texts(&app);
        let head1 = first_head_in(texts.clone()).expect("a head on screen");
        assert_eq!(
            head0, head1,
            "the held entry stays under the cursor on Agents"
        );
        assert!(
            texts.iter().any(|text| text.contains(" new")),
            "the arrivals mark new on Agents, got {texts:?}"
        );
    }

    #[test]
    fn a_popup_peek_opened_from_a_paused_pane_holds_across_two_arrivals() {
        // The same held entry through the popup Peek tab: opened from
        // a pane paused near the tail, the tab content starts at the
        // held entry in its own layout (never a Home-width offset into
        // the narrower box), so two arrivals leave the first visible
        // head in place and mark `new`. The popup parks at its top
        // (`pop.scroll = 0`): the held entry is the content it opens
        // on.
        let (old, new) = collapse_pair(2);
        let mut app = paused_peek_app(old);
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert!(!app.peek.following, "`k` pauses");
        app.popup = Some(popup::Popup {
            kind: popup::PopupKind::Agent,
            tab: popup::PopupTab::Peek,
            agent_id: Some("agent-a9".to_string()),
            ..Default::default()
        });
        assert_eq!(
            app.popup.as_ref().map(|pop| pop.scroll),
            Some(0),
            "a paused Peek tab opens at its top"
        );
        let head0 = first_head_in(popup_peek_texts(&app)).expect("a head on screen");
        let target = peek_target();
        crate::peek::on_fetched(&mut app.peek, &target, Ok(new), Some(&target), 120, false);
        assert_eq!(app.peek.fresh, 2, "both arrivals mark new");
        let texts = popup_peek_texts(&app);
        let head1 = first_head_in(texts.clone()).expect("a head on screen");
        assert_eq!(
            head0, head1,
            "the held entry stays under the cursor in the popup"
        );
        assert!(
            texts.iter().any(|text| text.contains(" new")),
            "the arrivals mark new in the popup, got {texts:?}"
        );
    }

    #[test]
    fn a_count_keeps_its_direction_in_the_peek_scroll() {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(PeekDoc {
            state: "ready".to_string(),
            lines: (0..20)
                .map(|i| PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: format!("line {i}"),
                    head: false,
                })
                .collect(),
            truncated: false,
        });
        app.home.focus = Pane::Peek;
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.peek.scroll, 5, "`5j` descends five lines");
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.peek.scroll, 0, "`5k` climbs five lines");
        assert_eq!(press(&mut app, "5"), Vec::new());
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(app.peek.scroll, 0, "a climb saturates at the top");
    }

    #[test]
    fn movement_keys_reach_the_list_away_from_peek() {
        let mut app = app_with_snapshot();
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.peek.scroll, 0);
        assert_eq!(app.keys.count, None, "a plain motion carries no count");
    }

    #[test]
    fn r_refetches_the_peek_pane_while_it_has_a_target() {
        // The pane is on screen (`p` opened it, peek focus): the
        // explicit refresh parks a peek fetch beside the snapshot
        // poll.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.open = true;
        app.home.focus = Pane::Peek;
        // The pane polls where it draws: size to the drawn pane.
        app.home.view_width = 120;
        app.home.view_height = 40;
        let effects = press(&mut app, "r");
        assert_eq!(effects.len(), 2);
        assert_eq!(effects[0], Effect::FetchSnapshot);
        match &effects[1] {
            Effect::FetchPeek {
                id,
                repo,
                number,
                role,
            } => {
                assert_eq!(id, "agent-a9");
                assert_eq!(repo, "repo-a");
                assert_eq!(*number, 41);
                assert_eq!(role.as_deref(), Some("worker"));
            }
            other => panic!("an explicit refresh refetches peek, got {other:?}"),
        }
    }

    #[test]
    fn an_explicit_refresh_parks_the_id_keyed_target() {
        // Ticket 1547 finding 1: the parked `r` refresh must carry the
        // agent id, or the worker's answer folds as stale and drops.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.open = true;
        app.home.focus = Pane::Peek;
        // The Home peek pane polls at 120 columns and up.
        app.home.view_width = 120;
        let effects = press(&mut app, "r");
        assert_eq!(effects.len(), 2);
        let parked = match &effects[1] {
            Effect::FetchPeek {
                id,
                repo,
                number,
                role,
            } => crate::peek::PeekTarget {
                id: id.clone(),
                repo: repo.clone(),
                number: *number,
                role: role.clone(),
            },
            other => panic!("an explicit refresh refetches peek, got {other:?}"),
        };
        assert_eq!(
            Some(parked),
            crate::peek::ask_for(&app),
            "the parked refresh matches the fold's current"
        );
    }

    #[test]
    fn r_on_agents_parks_the_id_keyed_refresh() {
        // Ticket 1605: the Agents screen's explicit refresh keys its
        // peek fetch by agent id, like Home does, so the worker's
        // answer folds as current instead of dropping as stale.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.screen = Screen::Agents;
        app.peek.open = true;
        let effects = press(&mut app, "r");
        assert_eq!(effects.len(), 2);
        assert_eq!(effects[0], Effect::FetchSnapshot);
        let parked = match &effects[1] {
            Effect::FetchPeek {
                id,
                repo,
                number,
                role,
            } => crate::peek::PeekTarget {
                id: id.clone(),
                repo: repo.clone(),
                number: *number,
                role: role.clone(),
            },
            other => panic!("an Agents refresh refetches peek, got {other:?}"),
        };
        assert_eq!(parked.id, "agent-a9", "the refresh names the agent");
        assert_eq!(
            Some(parked),
            crate::peek::ask_for(&app),
            "the parked refresh matches the fold's current"
        );
    }

    #[test]
    fn r_costs_zero_peek_calls_while_the_pane_is_hidden() {
        // Home with the list focused hides the peek pane: `r` polls
        // the snapshot only, and the worker it wakes parks nothing
        // to drain.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(
            press(&mut app, "r"),
            vec![Effect::FetchSnapshot],
            "a hidden pane makes zero peek calls, even on `r`"
        );
    }

    #[test]
    fn r_refetches_peek_on_the_agent_screen() {
        // Opening the agent view opens the pane too, so `r`
        // refetches peek there whatever holds Home's focus. Enter
        // opens the popup first (one peek and one timeline fetch),
        // then the view.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.home.focus = Pane::Agents;
        assert_eq!(press(&mut app, "Enter").len(), 2);
        assert!(app.popup.is_some(), "Enter opens the popup first");
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agent);
        assert!(app.peek.open, "Enter opens the pane with the view");
        assert_eq!(press(&mut app, "r").len(), 2);
    }

    #[test]
    fn r_costs_zero_peek_calls_without_a_target() {
        assert_eq!(
            press(&mut app_with_snapshot(), "r"),
            vec![Effect::FetchSnapshot]
        );
    }

    #[test]
    fn r_keeps_the_selection_the_peek_and_the_focus() {
        // `r` refetches through the worker effect only: the
        // selection, the peek pane state and the focus stay where
        // the operator left them, on both screens.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.open = true;
        app.peek.following = false;
        app.home.focus = Pane::Peek;
        let selected = app.selected.clone();
        let effects = press(&mut app, "r");
        assert!(effects.contains(&Effect::FetchSnapshot));
        assert_eq!(app.selected, selected, "`r` keeps the selection");
        assert!(app.peek.open, "`r` keeps the pane open");
        assert!(!app.peek.following, "`r` keeps the follow pin");
        assert_eq!(app.home.focus, Pane::Peek, "`r` keeps the focus");
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn a_peek_answer_folds_into_the_pane() {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        let doc = PeekDoc {
            state: "ready".to_string(),
            lines: vec![PeekLine {
                at: "t".to_string(),
                kind: String::new(),
                text: "curve summary written".to_string(),
                head: false,
            }],
            truncated: false,
        };
        let effects = update(
            &mut app,
            Event::PeekFetched {
                target: peek_target(),
                result: Ok(doc),
            },
        );
        assert_eq!(effects, Vec::new());
        assert_eq!(app.peek.shown, Some(peek_target()));
        assert!(!app.peek.miss);
        assert_eq!(app.peek.doc.as_ref().unwrap().lines.len(), 1);
    }

    #[test]
    fn the_pane_clears_when_the_selected_agent_leaves() {
        // The snapshot arrives without the selected agent: the old
        // peek text must go at once, not linger under a new title.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(crate::model::PeekDoc {
            state: "ready".to_string(),
            lines: vec![crate::model::PeekLine {
                at: "t".to_string(),
                kind: String::new(),
                text: "kept".to_string(),
                head: false,
            }],
            truncated: false,
        });
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(snapshot_with_agent("agent-other", "repo-b", 7, "worker")),
                etag: None,
                read_s: 0,
            })),
        );
        assert!(app.peek.shown.is_none(), "stale text never lingers");
        assert!(app.peek.doc.is_none());
        assert!(app.peek.unknown);
    }

    #[test]
    fn the_pane_clears_when_the_selection_loses_its_ticket() {
        // The selection moves to a ticketless row: any event clears
        // the old text for the no-ticket line, never the unknown one.
        let mut app = app_with_snapshot();
        let mut snapshot = snapshot_with_agent("agent-a9", "repo-a", 41, "worker");
        if let Some(crate::model::Section::Data(rows)) = snapshot.agents.as_mut() {
            rows.push(crate::model::AgentRow {
                id: Some("agent-free".to_string()),
                ..Default::default()
            });
        }
        app.snapshot = Some(snapshot);
        app.selected = Some("agent-free".to_string());
        app.peek.shown = Some(peek_target());
        update(&mut app, Event::Tick { now_epoch_s: 1012 });
        assert!(app.peek.shown.is_none());
        assert!(!app.peek.unknown, "a listed agent is never unknown");
    }

    #[test]
    fn k_while_following_pauses_the_peek_pane() {
        // `k` with peek focus pauses follow; `G` follows again. The
        // list motion never reaches the Home slot while focused.
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.peek.shown = Some(peek_target());
        app.peek.doc = Some(crate::model::PeekDoc {
            state: "ready".to_string(),
            lines: (0..20)
                .map(|i| crate::model::PeekLine {
                    at: "t".to_string(),
                    kind: String::new(),
                    text: format!("line {i}"),
                    head: false,
                })
                .collect(),
            truncated: false,
        });
        app.home.focus = Pane::Peek;
        assert!(app.peek.following);
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert!(!app.peek.following, "`k` pauses follow");
        assert_eq!(app.peek.scroll, 0, "the top saturates");
        assert_eq!(press(&mut app, "G"), Vec::new());
        assert!(app.peek.following, "`G` follows again");
    }

    #[test]
    fn every_key_leaves_exactly_one_focus_rule() {
        // The N1 rule at the App level: after every Tab, Shift-Tab,
        // `p`, `gp`, Esc, `/` and `:` exactly one pane carries the
        // heavy rule, so focus is never lost and never parks on a
        // hidden peek. Search and command editing never touch focus,
        // but the walk pins their flows too: open the line, Esc out.
        // The frame mirrors the draw path (peek lines ride along
        // while open, the lists alone while closed).
        // The walk repeats at every swept size, so the small
        // heights that overflow the lists keep the same promise.
        let sizes: Vec<(u16, u16)> = [60u16, 80]
            .into_iter()
            .flat_map(|width| (12u16..=21).map(move |height| (width, height)))
            .chain(
                [100u16, 120]
                    .into_iter()
                    .flat_map(|width| (12u16..=16).map(move |height| (width, height))),
            )
            .collect();
        for (width, height) in sizes {
            let mut app = app_with_snapshot();
            app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
            app.selected = Some("agent-a9".to_string());
            for key in [
                "p",
                "Tab",
                "Tab",
                "Tab",
                "g",
                "p",
                "Esc",
                "p",
                "Shift-Tab",
                "/",
                "Esc",
                ":",
                "Esc",
            ] {
                press(&mut app, key);
                let (peek, peek_head) = if app.peek.open {
                    let rows = peek::render_full_rows(
                        &app.peek,
                        app.snapshot.as_ref(),
                        width as usize,
                        false,
                    );
                    let head =
                        peek::newest_head(&app.peek, app.snapshot.as_ref(), width as usize, false);
                    (rows, head)
                } else {
                    (Vec::new(), None)
                };
                // The offset rides with the unscrolled rows, the same
                // pair the draw path assembles.
                let frame = home::home_frame_with_scroll(
                    &app.home,
                    app.snapshot.as_ref(),
                    app.selected.as_deref(),
                    0,
                    crate::render::Outage::Live { read_s: None },
                    width,
                    height,
                    false,
                    &peek,
                    peek_head,
                    app.peek.scroll,
                    app.peek.following,
                    "",
                    app.coloured(),
                );
                let rules = usize::from(frame.needs_heavy)
                    + usize::from(frame.agents_heavy)
                    + usize::from(frame.limits_heavy)
                    + usize::from(frame.peek_heavy);
                assert_eq!(
                    rules, 1,
                    "{width}x{height} after {key:?}: one rule, focus {:?} open {}, got {frame:?}",
                    app.home.focus, app.peek.open,
                );
            }
            assert!(!app.peek.open, "the walk ends with the pane closed");
            assert_eq!(app.home.focus, crate::layout::Pane::Limits);
            assert!(
                !app.search.editing && !app.command.editing,
                "the walk ends with both lines closed"
            );
        }
    }

    #[test]
    fn a_stale_peek_answer_is_dropped() {
        use crate::model::{PeekDoc, PeekLine};
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        let old = PeekTarget {
            id: String::new(),
            repo: "repo-b".to_string(),
            number: 7,
            role: None,
        };
        update(
            &mut app,
            Event::PeekFetched {
                target: old,
                result: Ok(PeekDoc {
                    state: "ready".to_string(),
                    lines: vec![PeekLine {
                        at: "t".to_string(),
                        kind: String::new(),
                        text: "stale".to_string(),
                        head: false,
                    }],
                    truncated: false,
                }),
            },
        );
        assert!(app.peek.shown.is_none(), "a stale answer changes nothing");
        assert!(app.peek.doc.is_none());
        assert!(!app.peek.miss);
    }

    #[test]
    fn a_lone_zero_starts_no_count() {
        // `0` alone carries no count: `0j` is one single step, while
        // the `0` in `10j` still extends the pending count to ten.
        let mut app = app_with_agents();
        assert_eq!(press(&mut app, "0"), Vec::new());
        assert_eq!(app.keys.count, None, "a lone `0` parks no count");
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a2"));
        let mut app = app_with_agents();
        assert_eq!(press(&mut app, "1"), Vec::new());
        assert_eq!(press(&mut app, "0"), Vec::new());
        assert_eq!(app.keys.count, Some(10));
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-a3"),
            "ten steps clamp to the last row"
        );
        assert!(!app.quit);
    }

    #[test]
    fn two_key_sequences_resolve_through_the_table() {
        // `gg` parks the prefix, then resolves as one table row.
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(app.keys.prefix, Some('g'));
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(app.keys.prefix, None, "the prefix clears once used");
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn a_broken_sequence_parks_nothing_and_stays_quiet() {
        // `g` then `x` matches no row: the prefix drops and the key
        // resolves alone (still unmapped), instead of sticking.
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(app.keys.prefix, Some('g'));
        assert_eq!(press(&mut app, "x"), Vec::new());
        assert_eq!(app.keys.prefix, None);
        assert_eq!(app.keys.count, None);
        assert!(!app.quit);
        assert_eq!(app.screen, Screen::Home);
    }

    #[test]
    fn za_folds_through_the_home_slot_and_p_toggles_peek() {
        // Ended rows fold by default; `za` unfolds them, `za` again
        // folds them back.
        let mut app = app_with_snapshot();
        // The peek pane draws at 120 columns and up, so the focus
        // walk sizes there.
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 120,
                    height: 40
                }
            ),
            Vec::new()
        );
        assert!(app.peek.following, "peek follows the selection by default");
        assert!(!app.peek.open, "the pane opens on `p`, not by default");
        assert!(app.home.fold_ended, "ended rows fold by default");
        assert_eq!(press(&mut app, "z"), Vec::new());
        assert_eq!(app.keys.prefix, Some('z'));
        assert_eq!(press(&mut app, "a"), Vec::new());
        assert!(!app.home.fold_ended, "`za` unfolds the ended rows");
        assert_eq!(press(&mut app, "z"), Vec::new());
        assert_eq!(press(&mut app, "a"), Vec::new());
        assert!(app.home.fold_ended, "`za` folds them again");
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(app.peek.open, "`p` opens the pane");
        assert!(app.peek.following, "`p` pins follow to the selection");
        assert_eq!(app.home.focus, Pane::Peek, "`p` moves focus to the pane");
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(!app.peek.open, "a second `p` closes the pane");
        assert_eq!(
            app.home.focus,
            Pane::Agents,
            "closing returns focus to Running now"
        );
    }

    #[test]
    fn gp_sets_peek_focus_while_open_and_stays_quiet_otherwise() {
        // `gp` moves focus to the pane while it is open (through
        // `Tab` or `p`); with the pane closed it stays quiet so
        // focus never parks where no pane shows.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        // The peek pane draws at 120 columns and up, so the focus
        // walk sizes there.
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 120,
                    height: 40
                }
            ),
            Vec::new()
        );
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(app.keys.prefix, Some('g'));
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert_eq!(app.keys.prefix, None, "the prefix clears once used");
        assert_eq!(app.home.focus, Pane::NeedsYou, "`gp` moves no focus");
        assert!(!app.peek.open, "the quiet jump never opens the pane");
        assert!(app.peek.following, "the quiet jump never touches follow");
        // Open the pane, leave it, jump back with `gp`.
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert_eq!(app.home.focus, Pane::Peek);
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        assert_eq!(app.home.focus, Pane::Agents);
        assert_eq!(press(&mut app, "g"), Vec::new());
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert_eq!(app.home.focus, Pane::Peek, "`gp` jumps to the open pane");
    }

    #[test]
    fn esc_on_peek_returns_focus_to_the_list_and_p_stays_quiet_on_agent() {
        // Esc on Peek returns focus to Running now (the pane stays
        // open); on the agent view `p` stays quiet because the pane
        // is the view.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        // The peek pane draws at 120 columns and up, so the focus
        // walk sizes there.
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 120,
                    height: 40
                }
            ),
            Vec::new()
        );
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert_eq!(app.home.focus, Pane::Peek);
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.home.focus, Pane::Agents, "Esc backs out to the list");
        assert!(app.peek.open, "Esc moves focus, never closes");
        assert!(!app.quit, "Esc never quits");
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.selected = Some("agent-a9".to_string());
        app.home.focus = Pane::Agents;
        assert_eq!(press(&mut app, "Enter").len(), 2);
        assert!(app.popup.is_some(), "Enter opens the popup first");
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agent);
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(app.peek.open, "`p` stays quiet on the agent view");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.screen, Screen::Home, "Esc closes the agent view");
    }

    #[test]
    fn the_open_pane_follows_the_selection_without_peek_focus() {
        // `p` opens the pane, Esc returns focus to Running now, and
        // moving the selection with `j` retargets the poll: polling
        // depends only on the pane being open, never on its focus.
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let rows = vec![
            AgentRow {
                id: Some("agent-a1".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            },
            AgentRow {
                id: Some("agent-a2".to_string()),
                repo: Some("repo-b".to_string()),
                number: Some(7),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            },
        ];
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(rows)),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-a1".to_string()),
            ..Default::default()
        };
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        // The pane polls where it draws: size to the drawn pane.
        app.home.view_width = 120;
        app.home.view_height = 40;
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(app.peek.open);
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.home.focus, Pane::Agents);
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a2"));
        let ask = crate::peek::ask_for(&app);
        assert_eq!(
            ask,
            Some(crate::peek::PeekTarget {
                id: "agent-a2".to_string(),
                repo: "repo-b".to_string(),
                number: 7,
                role: Some("worker".to_string()),
            }),
            "the open pane polls the moved selection"
        );
        let title = crate::peek::title_for(
            ask.as_ref(),
            app.peek.following,
            crate::peek::row_for_target(app.snapshot.as_ref(), ask.as_ref().unwrap()),
        );
        assert!(
            title.contains("repo-b#7"),
            "the title follows the selection, got {title:?}"
        );
    }

    #[test]
    fn esc_from_the_agent_view_restores_the_prior_open_state() {
        // Entering with the pane closed forces it open for the view;
        // Esc restores the closed state instead of leaving it open.
        // Entering with it open keeps it open on return.
        use crate::layout::Pane;
        let mut app = app_with_snapshot();
        app.snapshot = Some(snapshot_with_agent("agent-a9", "repo-a", 41, "worker"));
        app.selected = Some("agent-a9".to_string());
        app.home.focus = Pane::Agents;
        assert!(!app.peek.open);
        assert_eq!(press(&mut app, "Enter").len(), 2);
        assert!(app.popup.is_some(), "Enter opens the popup first");
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.screen, Screen::Agent);
        assert!(app.peek.open, "the view forces the pane open");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.screen, Screen::Home);
        assert!(!app.peek.open, "Esc restores the prior closed pane");
        assert_eq!(press(&mut app, "p"), Vec::new());
        assert!(app.peek.open);
        assert_eq!(press(&mut app, "Tab"), Vec::new());
        app.home.focus = Pane::Agents;
        assert_eq!(press(&mut app, "Enter").len(), 2);
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(app.peek.open, "Esc keeps a prior open pane");
    }

    #[test]
    fn running_now_keeps_its_mark_while_peek_holds_focus() {
        // The reverse bar stays on the selected Running-now row
        // while the Peek pane holds focus, so the open peek still
        // reads as following the selected row. Rows never carry a
        // mark; the draw path reverses the selected row instead.
        use crate::home::{HomeFrame, LineRole, TableTag};
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        fn selected_rows(frame: &HomeFrame) -> Vec<String> {
            frame
                .body
                .iter()
                .flat_map(|line| line.halves.iter())
                .filter(|half| {
                    half.table == TableTag::Agents && half.role == LineRole::Row && half.selected
                })
                .map(|half| half.text.clone())
                .collect()
        }
        let rows = vec![AgentRow {
            id: Some("agent-a9".to_string()),
            repo: Some("repo-a".to_string()),
            number: Some(41),
            role: Some("worker".to_string()),
            status: Some("running".to_string()),
            ..Default::default()
        }];
        let doc = Snapshot {
            agents: Some(Section::Data(rows)),
            ..Default::default()
        };
        for focus in [Pane::Agents, Pane::Peek] {
            let state = crate::home::HomeState {
                focus,
                view_width: 120,
                view_height: 40,
                ..crate::home::HomeState::default()
            };
            let frame = crate::home::home_frame(
                &state,
                Some(&doc),
                Some("agent-a9"),
                0,
                crate::render::Outage::Live { read_s: None },
                120,
                40,
                false,
                &[],
                "",
                true,
            );
            let selected = selected_rows(&frame);
            assert_eq!(
                selected.len(),
                1,
                "{focus:?} keeps the selection, got {selected:?}"
            );
            assert!(
                selected[0].contains("repo-a#41"),
                "{focus:?} selects the selected row, got {selected:?}"
            );
        }
    }

    #[test]
    fn a_huge_count_clamps_instead_of_wrapping() {
        // Ten digits saturate the pending count: without a clamp
        // the cast wraps and `j` would step up instead of clamping
        // down to the last row.
        let mut app = app_with_agents();
        for digit in "5000000000".chars() {
            assert_eq!(press(&mut app, &digit.to_string()), Vec::new());
        }
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-a3"),
            "a huge count clamps to the last row"
        );
        let mut app = app_with_agents();
        app.selected = Some("agent-a3".to_string());
        for digit in "5000000000".chars() {
            assert_eq!(press(&mut app, &digit.to_string()), Vec::new());
        }
        assert_eq!(press(&mut app, "k"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-a1"),
            "a huge count clamps to the first row"
        );
    }

    #[test]
    fn a_resize_sets_the_half_screen_distance() {
        // On a 12-row screen `Ctrl-d` moves six rows, not the
        // default ten: the state mirrors the terminal size through
        // `Event::Resize`, seeded at startup and on every resize.
        use crate::model::{AgentRow, Section};
        let rows = (1..=12)
            .map(|n| AgentRow {
                id: Some(format!("agent-{n:02}")),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(rows)),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-01".to_string()),
            ..Default::default()
        };
        app.home.focus = crate::layout::Pane::Agents;
        app.home.fold_ended = false;
        assert_eq!(app.home.view_height, 20, "the default before any size");
        assert_eq!(app.home.view_width, 80, "the default before any size");
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 80,
                    height: 12
                }
            ),
            Vec::new()
        );
        assert_eq!(app.home.view_height, 12);
        assert_eq!(app.home.view_width, 80);
        assert_eq!(press(&mut app, "Ctrl-d"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-07"),
            "half of 12 rows is six"
        );
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 80,
                    height: 40
                }
            ),
            Vec::new()
        );
        assert_eq!(press(&mut app, "Ctrl-u"), Vec::new());
        assert_eq!(
            app.selected.as_deref(),
            Some("agent-01"),
            "half of 40 rows clamps to the first row"
        );
    }

    #[test]
    fn a_resize_moves_a_stranded_peek_focus_to_a_drawn_pane() {
        // Ticket 1547: 120 to 80 with Peek focused left no heavy
        // underline until `Esc`. The resize probes the new size and
        // parks focus on the nearest drawn pane instead.
        let mut app = app_with_snapshot();
        app.peek.open = false;
        app.home.focus = crate::layout::Pane::Peek;
        app.home.view_width = 120;
        app.home.view_height = 40;
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 80,
                    height: 24
                }
            ),
            Vec::new()
        );
        assert_eq!(app.home.view_width, 80);
        assert_ne!(
            app.home.focus,
            crate::layout::Pane::Peek,
            "a stranded Peek focus moves on resize"
        );
    }

    #[test]
    fn a_resize_on_the_agent_view_keeps_the_home_focus() {
        // The agent view always draws the peek, so a resize there
        // must never run the Home-layout probe: it would demote a
        // Peek focus that Home restores on return.
        let mut app = app_with_snapshot();
        app.screen = Screen::Agent;
        app.home.focus = crate::layout::Pane::Peek;
        assert_eq!(
            update(
                &mut app,
                Event::Resize {
                    width: 80,
                    height: 24
                }
            ),
            Vec::new()
        );
        assert_eq!(app.home.view_width, 80);
        assert_eq!(
            app.home.focus,
            crate::layout::Pane::Peek,
            "an agent-view resize keeps the Home focus"
        );
    }

    #[test]
    fn esc_clears_a_pending_prefix_instead_of_closing() {
        let mut app = app_with_snapshot();
        press(&mut app, "g");
        press(&mut app, "5");
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(app.keys.prefix, None);
        assert_eq!(app.keys.count, None);
        assert_eq!(app.screen, Screen::Home);
        assert!(!app.quit);
    }

    #[test]
    fn a_tick_leaves_every_sticky_footer_alone() {
        // The 1 Hz beats between polls must not flip a miss, a
        // warning or a refusal back to ok. Without a snapshot `now`
        // the carried age has nothing to derive from, so it stays.
        for footer in [
            Footer::Down {
                age_s: 7,
                addr: None,
            },
            Footer::WrongToken,
            Footer::SchemaWarning {
                line: "schema newer than this TUI".to_string(),
                age_s: 7,
            },
            Footer::ApiMismatch {
                line: "this TUI was built for API 1".to_string(),
            },
            Footer::Waiting {
                addr: "127.0.0.1:8420".to_string(),
            },
        ] {
            let mut app = app_with_snapshot();
            app.footer = Some(footer.clone());
            update(&mut app, Event::Tick { now_epoch_s: 1012 });
            assert_eq!(app.footer, Some(footer), "a tick keeps the sticky footer");
            assert!(app.snapshot.is_some(), "a tick never blanks the panes");
        }
    }

    #[test]
    fn a_refusal_keeps_its_footer_while_later_snapshots_land() {
        use crate::client::SnapshotFetch;
        let mut app = App::default();
        app.footer = Some(Footer::ApiMismatch {
            line: words::api_mismatch_line(BUILT_API_VERSION, BUILT_API_VERSION + 1),
        });
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert!(
            app.snapshot.is_some(),
            "directly-read fleet data lands beneath a refusal"
        );
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "the refusal footer survives a later poll"
        );
        update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot::default()),
                etag: None,
                read_s: 0,
            })),
        );
        assert!(
            app.snapshot.is_some(),
            "worker answers land beneath a refusal too"
        );
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "the refusal footer survives a worker poll"
        );
    }

    #[test]
    fn a_changed_schema_emits_a_version_recheck() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(app.last_schema, Some(BUILT_SCHEMA_VERSION));
        // The first snapshot at the checked schema re-checks nothing.
        let same = update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        assert_eq!(same, Vec::new());
        // A snapshot carrying a new schema re-reads the version route.
        let recheck = update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        assert_eq!(recheck, vec![Effect::FetchVersion]);
        assert_eq!(app.last_schema, Some(BUILT_SCHEMA_VERSION + 1));
        // The same schema on the next poll is quiet again.
        let quiet = update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        assert_eq!(quiet, Vec::new());
    }

    #[test]
    fn a_first_snapshot_at_a_new_schema_emits_a_version_recheck() {
        use crate::client::ClientError;
        use crate::client::SnapshotFetch;
        use crate::model::VersionDoc;
        // Down at startup, back up at schema 11 against built-for 10:
        // no version answer ever arrived, so the first fresh snapshot
        // compares against the built-for schema and re-reads the
        // version route instead of settling on a permanent ok.
        let mut app = App::default();
        app.note_fetch(Err(ClientError::Down("refused".to_string())));
        assert_eq!(app.last_schema, None);
        let recheck = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(recheck, vec![Effect::FetchVersion]);
        assert!(app.snapshot.is_some());
        // The re-check lands the startup-style warning on the footer.
        update(
            &mut app,
            Event::Version {
                version: Some(VersionDoc {
                    api: BUILT_API_VERSION,
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                }),
            },
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the newer schema warns instead of a permanent ok"
        );
        // A first snapshot at the built-for schema stays quiet.
        let mut quiet_app = App::default();
        let quiet = quiet_app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(quiet, Vec::new());
        assert_eq!(
            quiet_app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
    }

    #[test]
    fn a_failed_version_recheck_re_arms_the_next_poll() {
        use crate::client::ClientError;
        use crate::client::SnapshotFetch;
        use crate::model::VersionDoc;
        // Rolling upgrade between the startup version read and the
        // first snapshot poll, with the server mid-restart when the
        // re-check fires: the re-check fails, so the move must stay
        // pending instead of settling on a permanent ok.
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        let recheck = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(recheck, vec![Effect::FetchVersion]);
        assert_eq!(
            update(&mut app, Event::Version { version: None }),
            Vec::new()
        );
        assert!(app.snapshot.is_some(), "the stored data stays on screen");
        assert_eq!(
            app.last_schema,
            Some(BUILT_SCHEMA_VERSION),
            "a failed re-check resets toward the built-for schema"
        );
        // The next poll at the same schema re-emits the re-check,
        // and the now-answering version route lands the warning.
        let again = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(again, vec![Effect::FetchVersion]);
        update(
            &mut app,
            Event::Version {
                version: Some(VersionDoc {
                    api: BUILT_API_VERSION,
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                }),
            },
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the retried re-check warns, got {:?}",
            app.footer
        );
        // A failed re-check at the built-for schema re-arms nothing:
        // the next identical poll stays quiet.
        let mut quiet = App::default();
        quiet.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(
            quiet.note_fetch(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
            Vec::new()
        );
        assert_eq!(
            update(&mut quiet, Event::Version { version: None }),
            Vec::new()
        );
        assert_eq!(
            quiet.note_fetch(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
            Vec::new(),
            "no spurious re-check at the built-for schema"
        );
        // A wrong token is not a version answer either, but the
        // move must still re-arm through the same path.
        let mut denied = App::default();
        denied.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION,
        });
        assert_eq!(
            denied.note_fetch(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
            vec![Effect::FetchVersion]
        );
        denied.note_fetch(Err(ClientError::Unauthorized));
        assert_eq!(denied.footer, Some(Footer::WrongToken));
        assert_eq!(
            update(&mut denied, Event::Version { version: None }),
            Vec::new()
        );
        assert_eq!(
            denied.note_fetch(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
            vec![Effect::FetchVersion],
            "the move survives a 401 between the polls"
        );
    }

    #[test]
    fn a_version_answer_while_refused_polls_version_only_until_rebuilt() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.footer = Some(Footer::ApiMismatch {
            line: words::api_mismatch_line(BUILT_API_VERSION, BUILT_API_VERSION + 1),
        });
        // A failed version poll keeps the refusal and resumes nothing.
        assert_eq!(
            update(&mut app, Event::Version { version: None }),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        assert!(app.snapshot.is_none());
        // A still-mismatched answer keeps the refusal without a fetch.
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION + 1,
                        schema_version: BUILT_SCHEMA_VERSION,
                    }),
                }
            ),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        // A rebuilt server drops the refusal and resumes snapshots.
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION,
                        schema_version: BUILT_SCHEMA_VERSION,
                    }),
                }
            ),
            vec![Effect::FetchSnapshot]
        );
        assert!(!matches!(app.footer, Some(Footer::ApiMismatch { .. })));
    }

    #[test]
    fn a_version_recheck_sets_the_warning_without_a_snapshot_poll() {
        use crate::model::VersionDoc;
        let mut app = app_with_snapshot();
        app.last_schema = Some(BUILT_SCHEMA_VERSION);
        assert_eq!(
            update(
                &mut app,
                Event::Version {
                    version: Some(VersionDoc {
                        api: BUILT_API_VERSION,
                        schema_version: BUILT_SCHEMA_VERSION + 1,
                    }),
                }
            ),
            Vec::new()
        );
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        assert!(app.snapshot.is_some(), "the warning keeps the panes");
    }

    #[test]
    fn a_401_keeps_its_own_footer_and_a_304_keeps_the_screen() {
        use crate::client::ClientError;
        use crate::client::SnapshotFetch;
        let mut app = app_with_snapshot();
        app.note_fetch(Err(ClientError::Unauthorized));
        assert_eq!(app.footer, Some(Footer::WrongToken));
        assert!(app.snapshot.is_some());
        app.note_fetch(Ok(SnapshotFetch::NotModified));
        assert!(app.snapshot.is_some());
        assert_eq!(app.footer, Some(Footer::WrongToken));
        let mut plain = app_with_snapshot();
        plain.note_fetch(Err(ClientError::Down("boom".to_string())));
        assert!(matches!(plain.footer, Some(Footer::Down { .. })));
    }

    #[test]
    fn a_worker_401_keeps_wrong_token_against_later_misses() {
        use crate::client::ClientError;
        // The worker hands its client result over untouched, and the
        // pure transition keeps the wrong-token sentence: a direct
        // 401 that a later down poll would otherwise overwrite.
        let mut app = app_with_snapshot();
        assert_eq!(
            update(&mut app, Event::Fetched(Err(ClientError::Unauthorized))),
            Vec::new()
        );
        assert_eq!(app.footer, Some(Footer::WrongToken));
        assert!(app.snapshot.is_some(), "a 401 never blanks the panes");
        assert_eq!(
            update(
                &mut app,
                Event::Fetched(Err(ClientError::Down("boom".to_string()))),
            ),
            Vec::new()
        );
        assert_eq!(
            app.footer,
            Some(Footer::WrongToken),
            "a later miss must not overwrite the wrong-token sentence"
        );
    }

    #[test]
    fn a_failed_first_poll_names_the_address_until_recovery() {
        use crate::client::{ClientError, SnapshotFetch};
        use crate::render::footer_line;
        // Startup sets the waiting footer with the poll interval;
        // the first failed poll flips it to the cold down state
        // carrying the tried address, a second miss keeps it, and
        // the first success clears it with no residue.
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: "127.0.0.1:8420".to_string(),
            }),
            poll_s: 2,
            ..Default::default()
        };
        app.note_fetch(Err(ClientError::Down("refused".to_string())));
        assert_eq!(app.missed, 1, "the miss still counts");
        assert_eq!(
            app.footer,
            Some(Footer::Down {
                age_s: 0,
                addr: Some("127.0.0.1:8420".to_string()),
            }),
            "the failed first poll carries the address into down"
        );
        let line = footer_line(&app);
        assert!(
            line.contains("Cannot reach the server at")
                && line.contains("127.0.0.1:8420")
                && line.contains("retrying in 2 s."),
            "the footer names the address and the retry, got {line:?}"
        );
        app.note_fetch(Err(ClientError::Down("refused".to_string())));
        assert_eq!(
            app.footer,
            Some(Footer::Down {
                age_s: 0,
                addr: Some("127.0.0.1:8420".to_string()),
            }),
            "a second miss keeps the address"
        );
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
        assert_eq!(app.missed, 0);
        assert!(
            !footer_line(&app).contains("Cannot reach the server"),
            "the first success clears the sentence, got {:?}",
            footer_line(&app)
        );
    }

    #[test]
    fn the_cold_countdown_walks_the_backoff_and_ticks_down() {
        use crate::client::{ClientError, SnapshotFetch};
        use crate::render::footer_line;
        // Down from the start at the default interval: the first
        // miss names one interval, the second two, the third four,
        // because the streak counts the startup direct poll, which
        // never stepped the worker schedule. The header then counts
        // down to the retry instead of repeating the interval.
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: "127.0.0.1:8420".to_string(),
            }),
            poll_s: 5,
            ..Default::default()
        };
        let miss = |app: &mut App| {
            app.note_fetch(Err(ClientError::Down("refused".to_string())));
        };
        miss(&mut app);
        assert_eq!(app.missed, 1);
        assert_eq!(app.retry_in_s, 5, "the first miss names one interval");
        assert!(
            footer_line(&app).contains("retrying in 5 s."),
            "got {:?}",
            footer_line(&app)
        );
        miss(&mut app);
        assert_eq!(app.retry_in_s, 10, "the second miss names two intervals");
        miss(&mut app);
        assert_eq!(app.missed, 3);
        assert_eq!(
            app.retry_in_s, 20,
            "three misses walk to the third backoff step, not the bare interval"
        );
        assert!(
            footer_line(&app).contains("retrying in 20 s."),
            "got {:?}",
            footer_line(&app)
        );
        // Ten seconds pass: the header shows the seconds left.
        for tick in 1..=10u64 {
            update(&mut app, Event::Tick { now_epoch_s: tick });
        }
        assert_eq!(app.retry_in_s, 10, "the countdown ticks down, got it");
        assert!(
            footer_line(&app).contains("retrying in 10 s."),
            "got {:?}",
            footer_line(&app)
        );
        // `r` retries at once and re-arms the full wait with it.
        let effects = press(&mut app, "r");
        assert!(
            effects.contains(&Effect::FetchSnapshot),
            "`r` still retries at once, got {effects:?}"
        );
        assert_eq!(
            app.retry_in_s, 20,
            "`r` restamps the timer to the full wait, got it"
        );
        // The first success clears the sentence with no residue.
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(
            app.footer,
            Some(Footer::Ok {
                age_s: 0,
                read_s: None
            })
        );
        assert!(
            !footer_line(&app).contains("Cannot reach the server"),
            "the first success clears the sentence, got {:?}",
            footer_line(&app)
        );
    }

    #[test]
    fn the_cold_first_wait_meets_the_capped_first_deadline() {
        use crate::client::ClientError;
        use crate::constants::retry_interval_s;
        // A slow interval must not part the header from the
        // worker's very first wait: that deadline rides step 0 of
        // the shared backoff, so the first cold miss shows that
        // same capped step for every interval, 60 included.
        for (poll_s, shown) in [(1u64, 1u64), (5, 5), (30, 30), (60, 30)] {
            let mut app = App {
                footer: Some(Footer::Waiting {
                    addr: "127.0.0.1:8420".to_string(),
                }),
                poll_s,
                ..Default::default()
            };
            app.note_fetch(Err(ClientError::Down("refused".to_string())));
            assert_eq!(app.missed, 1);
            assert_eq!(
                app.retry_in_s,
                retry_interval_s(poll_s, 0),
                "the first cold miss shows step 0 of the shared backoff at poll {poll_s}"
            );
            assert_eq!(
                app.retry_in_s, shown,
                "the cap holds the first cold wait at poll {poll_s}"
            );
        }
    }

    #[test]
    fn the_warm_outage_counts_without_the_direct_poll_step() {
        use crate::client::ClientError;
        // A live dashboard carries no direct-poll step in its
        // streak: two misses name two intervals, matching the
        // worker's own walk exactly.
        let mut app = app_with_snapshot();
        app.poll_s = 5;
        app.note_fetch(Err(ClientError::Down("boom".to_string())));
        assert_eq!(app.missed, 1);
        assert_eq!(
            app.retry_in_s, 10,
            "the first warm miss names two intervals"
        );
        app.note_fetch(Err(ClientError::Down("boom".to_string())));
        assert_eq!(app.missed, 2);
        assert_eq!(app.retry_in_s, 20, "the second warm miss names four");
    }

    #[test]
    fn a_304_ends_the_miss_streak_like_the_worker() {
        use crate::client::{ClientError, SnapshotFetch};
        // A 304 proves the server answered: the streak ends here
        // exactly like the worker's own reset, so the two counts
        // stay in lockstep and the next poll rides the bare
        // interval again.
        let mut app = app_with_snapshot();
        app.poll_s = 5;
        app.note_fetch(Err(ClientError::Down("boom".to_string())));
        app.note_fetch(Err(ClientError::Down("boom".to_string())));
        assert_eq!(app.missed, 2);
        app.note_fetch(Ok(SnapshotFetch::NotModified));
        assert_eq!(app.missed, 0, "a 304 ends the streak");
        assert_eq!(app.retry_in_s, 5, "the next poll rides the bare interval");
        assert!(app.snapshot.is_some(), "a 304 keeps the panes");
    }

    #[test]
    fn a_direct_poll_keeps_the_startup_schema_warning() {
        use crate::client::SnapshotFetch;
        use crate::model::VersionDoc;
        // Startup against schema 11 warns; the first direct poll at
        // the same schema must not flip the footer back to ok.
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        let effects = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(effects, Vec::new());
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the startup warning survives the first direct poll"
        );
        assert!(app.snapshot.is_some());
        // A direct poll carrying a newer schema re-reads the version
        // route instead of absorbing the change silently.
        let recheck = app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 2,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(recheck, vec![Effect::FetchVersion]);
    }

    #[test]
    fn a_worker_poll_keeps_the_startup_schema_warning() {
        use crate::model::VersionDoc;
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        let effects = update(
            &mut app,
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
        );
        assert_eq!(effects, Vec::new());
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the startup warning survives the first worker poll"
        );
        assert!(app.snapshot.is_some());
    }

    #[test]
    fn a_miss_keeps_a_displayed_schema_warning() {
        use crate::client::ClientError;
        use crate::client::SnapshotFetch;
        use crate::model::VersionDoc;
        // Server at a newer schema warns; one failed poll during a
        // restart must not flip the warning to down, and the next
        // same-schema success must keep the warning instead of
        // settling on ok with no re-check.
        let mut app = App::default();
        app.note_version(&VersionDoc {
            api: BUILT_API_VERSION,
            schema_version: BUILT_SCHEMA_VERSION + 1,
        });
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(Snapshot {
                schema_version: BUILT_SCHEMA_VERSION + 1,
                ..Default::default()
            }),
            etag: None,
            read_s: 0,
        }));
        assert!(matches!(app.footer, Some(Footer::SchemaWarning { .. })));
        assert_eq!(
            app.note_fetch(Err(ClientError::Down("restart".to_string()))),
            Vec::new()
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the warning survives a failed poll, got {:?}",
            app.footer
        );
        assert_eq!(
            app.note_fetch(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(Snapshot {
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                    ..Default::default()
                }),
                etag: None,
                read_s: 0,
            })),
            Vec::new()
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the warning stands after the same-schema recovery, got {:?}",
            app.footer
        );
        // A timeout misses through the Slow template, and the worker
        // path folds the same way: both keep the warning too.
        assert_eq!(
            app.note_fetch(Err(ClientError::Slow {
                elapsed_s: 3,
                detail: "timeout".to_string(),
            })),
            Vec::new()
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the warning survives a slow poll, got {:?}",
            app.footer
        );
        assert_eq!(
            update(
                &mut app,
                Event::Fetched(Err(ClientError::Down("restart".to_string()))),
            ),
            Vec::new()
        );
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the warning survives a worker miss, got {:?}",
            app.footer
        );
    }

    #[test]
    fn search_types_jump_and_step_without_hiding_rows() {
        use crate::layout::Pane;
        use crate::model::{AgentRow, NeedsYouItem, Section};
        let mut app = App {
            snapshot: Some(Snapshot {
                needs_you: Some(Section::Data(crate::model::NeedsYou {
                    items: vec![NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        title: Some("Choose a cache layout".to_string()),
                        why: Some("Quiet queue, no output for a while.".to_string()),
                        ..Default::default()
                    }],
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
                ])),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            ..Default::default()
        };
        // `/` opens the search box; typing never reaches the key
        // table, so a `q` being typed never quits.
        app.home.focus = Pane::Agents;
        assert_eq!(press(&mut app, "/"), Vec::new());
        assert!(app.search.editing);
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert!(!app.quit, "typing `q` in search never quits");
        assert_eq!(app.search.query, "q");
        for key in ["u", "i", "e", "t"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.search.query, "quiet");
        // Incremental: the first hit (the needs item) is already
        // under the cursor while still editing.
        assert_eq!(app.home.focus, Pane::NeedsYou);
        assert_eq!(app.home.need_cursor, 0);
        assert_eq!(app.prompt_line().as_deref(), Some("/quiet"));
        // `Enter` keeps the query for `n` / `N`; `n` jumps to the
        // agent hit, `N` jumps back, and no row is ever hidden.
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(!app.search.editing);
        assert_eq!(app.prompt_line().as_deref(), Some("/quiet (1/1)"));
        let rows_before = crate::home::visible_ids(app.snapshot.as_ref().unwrap(), true).len();
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(press(&mut app, "N"), Vec::new());
        let rows_after = crate::home::visible_ids(app.snapshot.as_ref().unwrap(), true).len();
        assert_eq!(rows_before, rows_after, "search hides no rows");
        assert_eq!(rows_after, 2);
    }

    #[test]
    fn search_steps_across_panes_and_esc_cancels() {
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(vec![
                    AgentRow {
                        id: Some("agent-a1".to_string()),
                        repo: Some("repo-a".to_string()),
                        number: Some(1),
                        role: Some("worker".to_string()),
                        status: Some("running".to_string()),
                        ..Default::default()
                    },
                    AgentRow {
                        id: Some("agent-a2".to_string()),
                        repo: Some("repo-a".to_string()),
                        number: Some(2),
                        role: Some("worker".to_string()),
                        status: Some("running".to_string()),
                        ..Default::default()
                    },
                ])),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-a1".to_string()),
            ..Default::default()
        };
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        assert_eq!(press(&mut app, "/"), Vec::new());
        // The haystack is the displayed text, so the query names the
        // ticket ref the rows print, never the undisplayed id.
        for key in ["r", "e", "p", "o", "-", "a"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.prompt_line().as_deref(), Some("/repo-a"));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        // First hit is agent-a1; `n` wraps a1 -> a2 -> a1.
        assert_eq!(app.selected.as_deref(), Some("agent-a1"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a2"));
        assert_eq!(app.prompt_line().as_deref(), Some("/repo-a (2/2)"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a1"));
        assert_eq!(press(&mut app, "N"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a2"));
        // A query with no hits stays quiet and says so.
        assert_eq!(press(&mut app, "/"), Vec::new());
        for key in ["z", "z", "z"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.prompt_line().as_deref(), Some("/zzz"));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some("/zzz (no matches)"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        // `/` restarts the box and `Esc` drops the query and restores
        // the cursor and the selection to before `/` opened.
        assert_eq!(press(&mut app, "/"), Vec::new());
        for key in ["r", "e", "p", "o"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.selected.as_deref(), Some("agent-a1"));
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(!app.search.editing);
        assert_eq!(app.selected.as_deref(), Some("agent-a2"));
        assert_eq!(app.home.focus, Pane::Agents);
        assert_eq!(app.prompt_line(), None);
        assert_eq!(press(&mut app, "n"), Vec::new(), "no query, no jump");
    }

    #[test]
    fn search_on_agents_ignores_needs_you_hits() {
        use crate::layout::Pane;
        use crate::model::{AgentRow, NeedsYouItem, Section};
        let mut app = App {
            snapshot: Some(Snapshot {
                needs_you: Some(Section::Data(crate::model::NeedsYou {
                    items: vec![NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        title: Some("Choose a cache layout".to_string()),
                        ..Default::default()
                    }],
                    ..Default::default()
                })),
                agents: Some(Section::Data(vec![AgentRow {
                    id: Some("agent-a9".to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(41),
                    role: Some("worker".to_string()),
                    status: Some("running".to_string()),
                    ..Default::default()
                }])),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-a9".to_string()),
            screen: Screen::Agents,
            ..Default::default()
        };
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        // `cache` names only the needs-you item: on Agents the query
        // matches nothing, moves nothing and says so, instead of
        // jumping to an invisible Home row.
        assert_eq!(press(&mut app, "/"), Vec::new());
        for key in ["c", "a", "c", "h", "e"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some("/cache (no matches)"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(app.search.current, 0);
    }

    #[test]
    fn a_refetch_clamps_a_kept_search_index() {
        // A kept query matches five rows; `n` twice parks the cursor
        // on the third hit. A poll that shrinks the snapshot to one
        // match reclamps the kept index, so the prompt reads (1/1)
        // instead of (3/1) until the next `n` wraps.
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let rows: Vec<AgentRow> = (1..=5)
            .map(|n| AgentRow {
                id: Some(format!("agent-w{n}")),
                repo: Some("repo-w".to_string()),
                number: Some(n),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            })
            .collect();
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(rows)),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-w1".to_string()),
            ..Default::default()
        };
        app.home.focus = Pane::Agents;
        app.home.fold_ended = false;
        assert_eq!(press(&mut app, "/"), Vec::new());
        for key in ["w", "o", "r", "k", "e", "r"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.search.current, 2);
        assert_eq!(app.prompt_line().as_deref(), Some("/worker (3/5)"));
        let small = Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-w1".to_string()),
                repo: Some("repo-w".to_string()),
                number: Some(1),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        };
        app.note_fetch(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(small),
            etag: None,
            read_s: 0,
        }));
        assert_eq!(app.search.current, 0);
        assert_eq!(app.prompt_line().as_deref(), Some("/worker (1/1)"));
        assert_eq!(press(&mut app, "n"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some("/worker (1/1)"));
    }

    #[test]
    fn the_command_line_runs_every_version_1_command() {
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        use crate::theme::Theme;
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(vec![
                    AgentRow {
                        id: Some("agent-a9".to_string()),
                        repo: Some("repo-a".to_string()),
                        number: Some(41),
                        role: Some("worker".to_string()),
                        status: Some("running".to_string()),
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
                ])),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: Some("agent-a9".to_string()),
            ..Default::default()
        };
        app.home.focus = Pane::NeedsYou;
        // `:42` is not a thing here, `:41` jumps to the ticket row.
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert!(app.command.editing);
        for key in ["4", "1"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.prompt_line().as_deref(), Some(":41"));
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert!(!app.command.editing);
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(app.home.focus, Pane::Agents);
        // `:theme light` switches the theme, `:ascii` the glyphs,
        // `:help` the overlay, and an unknown line answers with
        // the no-match line instead of staying quiet.
        for (keys, check) in [
            (
                vec![":", "t", "h", "e", "m", "e", " ", "l", "i", "g", "h", "t"],
                "theme",
            ),
            (vec![":", "a", "s", "c", "i", "i"], "ascii"),
            (vec![":", "h", "e", "l", "p"], "help"),
            (vec![":", "f", "r", "o", "b"], "unknown"),
        ] {
            for key in keys {
                assert_eq!(press(&mut app, key), Vec::new());
            }
            assert_eq!(press(&mut app, "Enter"), Vec::new());
            match check {
                "theme" => {
                    assert_eq!(
                        app.palette.theme,
                        Theme::Light,
                        ":theme re-resolves the stored palette"
                    );
                }
                "ascii" => assert!(app.ascii),
                "help" => assert!(app.home.show_help),
                _ => assert!(!app.quit),
            }
            app.home.show_help = false;
        }
        // `:q` quits with exit 0.
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert_eq!(press(&mut app, "Enter"), vec![Effect::Quit(0)]);
        assert!(app.quit);
    }

    #[test]
    fn theme_auto_uses_the_stored_answer_without_reading_the_environment() {
        // N1: `:theme auto` maps purely over the stored startup
        // answer, never re-reading `COLORFGBG` mid-run.
        use crate::theme::Theme;
        let mut app = App {
            auto_theme: Theme::Light,
            ..Default::default()
        };
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["t", "h", "e", "m", "e", " ", "a", "u", "t", "o"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.palette.theme,
            Theme::Light,
            ":theme auto takes the stored answer"
        );
        app.auto_theme = Theme::Dark;
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["t", "h", "e", "m", "e", " ", "a", "u", "t", "o"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.palette.theme,
            Theme::Dark,
            "a changed stored answer maps on the next switch"
        );
    }

    #[test]
    fn colour_gated_marks_follow_the_stored_palette_depth() {
        // The `★` recommended marker reads at every depth but
        // `NO_COLOR`: the frame assembly derives it from the stored
        // palette through `coloured`, never from a parallel flag, so
        // a `None`-depth app can never print a star.
        use crate::theme::{ColorDepth, Palette, Theme};
        for (depth, want) in [
            (ColorDepth::None, false),
            (ColorDepth::Ansi16, true),
            (ColorDepth::Palette256, true),
            (ColorDepth::Truecolor, true),
        ] {
            let app = App {
                palette: Palette::resolve(Theme::Dark, depth),
                ..Default::default()
            };
            assert_eq!(app.coloured(), want, "coloured at {depth:?}");
        }
    }

    #[test]
    fn go_to_candidate_rows_strip_control_bytes() {
        // N2: an id carrying an escape sequence still lists (so the
        // row stays reachable), but the row carries no control
        // bytes to the buffer.
        use crate::model::{AgentRow, Section};
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(vec![AgentRow {
                    id: Some("agent-\u{1b}[2J9".to_string()),
                    repo: Some("repo-a".to_string()),
                    number: Some(41),
                    role: Some("worker".to_string()),
                    status: Some("running".to_string()),
                    ..Default::default()
                }])),
                ..Default::default()
            }),
            ..Default::default()
        };
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["a", "g", "e", "n", "t"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        let rows = app.command_candidate_rows();
        assert_eq!(rows.len(), 1, "the row still lists, got {rows:?}");
        assert!(
            rows[0].contains("agent-"),
            "the readable id survives cleaning, got {:?}",
            rows[0]
        );
        assert!(
            rows.iter().all(|row| !row.chars().any(|c| c.is_control())),
            "no control byte reaches the candidate rows, got {rows:?}"
        );
    }

    #[test]
    fn slash_and_colon_close_the_help_overlay_first() {
        // `/` and `:` close an open help overlay instead of opening
        // under it; the next press opens the line.
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(app.home.show_help);
        assert_eq!(press(&mut app, "/"), Vec::new());
        assert!(!app.home.show_help);
        assert!(!app.search.editing, "the first press only closes");
        assert_eq!(press(&mut app, "/"), Vec::new());
        assert!(app.search.editing);
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert_eq!(press(&mut app, "?"), Vec::new());
        assert!(app.home.show_help);
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert!(!app.home.show_help);
        assert!(!app.command.editing, "the first press only closes");
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert!(app.command.editing);
    }

    #[test]
    fn go_to_selects_by_id_lists_candidates_and_says_no_match() {
        use crate::layout::Pane;
        use crate::model::{AgentRow, Section};
        let mut app = App {
            snapshot: Some(Snapshot {
                agents: Some(Section::Data(vec![
                    AgentRow {
                        id: Some("agent-a9".to_string()),
                        repo: Some("repo-a".to_string()),
                        number: Some(41),
                        role: Some("worker".to_string()),
                        status: Some("running".to_string()),
                        ..Default::default()
                    },
                    AgentRow {
                        id: Some("agent-a2".to_string()),
                        repo: Some("repo-a".to_string()),
                        number: Some(42),
                        role: Some("worker".to_string()),
                        status: Some("running".to_string()),
                        ..Default::default()
                    },
                ])),
                ..Default::default()
            }),
            footer: Some(Footer::Ok {
                age_s: 0,
                read_s: None,
            }),
            selected: None,
            ..Default::default()
        };
        app.home.focus = Pane::NeedsYou;
        app.home.fold_ended = false;
        // `:agent-a9<Enter>` selects the row and focuses Running now.
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["a", "g", "e", "n", "t", "-", "a", "9"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(app.prompt_line().as_deref(), Some(":agent-a9"));
        assert_eq!(
            app.command_candidate_rows(),
            vec!["repo-a#41 agent-a9".to_string()],
            "the id query lists its row above the prompt"
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        assert_eq!(app.home.focus, Pane::Agents);
        // `:4` lists every ticket containing it; Enter takes the first.
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert_eq!(press(&mut app, "4"), Vec::new());
        assert_eq!(
            app.command_candidate_rows(),
            vec![
                "repo-a#41 agent-a9".to_string(),
                "repo-a#42 agent-a2".to_string(),
            ]
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(app.selected.as_deref(), Some("agent-a9"));
        // A query with no match says so in words, both while editing
        // and after submit; the next key clears the feedback.
        assert_eq!(press(&mut app, ":"), Vec::new());
        for key in ["z", "z", "z"] {
            assert_eq!(press(&mut app, key), Vec::new());
        }
        assert_eq!(
            app.command_candidate_rows(),
            vec![":zzz (no matches)".to_string()]
        );
        assert_eq!(press(&mut app, "Enter"), Vec::new());
        assert_eq!(
            app.prompt_line().as_deref(),
            Some(":zzz (no matches)"),
            "an unknown command gives one short feedback line"
        );
        assert_eq!(press(&mut app, "j"), Vec::new());
        assert_eq!(app.prompt_line(), None);
    }

    #[test]
    fn command_esc_drops_the_line_and_backspace_deletes() {
        let mut app = app_with_snapshot();
        assert_eq!(press(&mut app, ":"), Vec::new());
        assert_eq!(press(&mut app, "q"), Vec::new());
        assert_eq!(press(&mut app, "Backspace"), Vec::new());
        assert_eq!(app.prompt_line().as_deref(), Some(":"));
        assert_eq!(press(&mut app, "Esc"), Vec::new());
        assert!(!app.command.editing);
        assert!(!app.quit, "dropping the line never quits");
        assert_eq!(app.prompt_line(), None);
    }

    #[test]
    fn a_mid_run_api_major_change_keeps_the_directly_read_panes() {
        use crate::model::VersionDoc;
        let mut app = app_with_snapshot();
        app.etag = Some("abc".to_string());
        app.last_schema = Some(BUILT_SCHEMA_VERSION);
        update(
            &mut app,
            Event::Version {
                version: Some(VersionDoc {
                    api: BUILT_API_VERSION + 1,
                    schema_version: BUILT_SCHEMA_VERSION + 1,
                }),
            },
        );
        assert!(matches!(app.footer, Some(Footer::ApiMismatch { .. })));
        assert!(
            app.snapshot.is_some(),
            "a refusal never drops directly-read fleet data"
        );
        assert_eq!(
            app.etag.as_deref(),
            Some("abc"),
            "a refusal keeps the generation marker too"
        );
    }
}
